#!/usr/bin/env python3
"""install/register_hook.py — обратимая регистрация InstructionsLoaded, PreToolUse,
PreCompact и PostToolUse.

Merge блоков в ~/.claude/settings.json:
- InstructionsLoaded: hooks/instructions_check.py
- PreToolUse (Bash): hooks/noise_rewrite.py
- PreToolUse (Bash): hooks/no_hidden_agents.py — сторож lane-пути
  (наряд hook-reg): без записи в settings.json гейт существует
  только в репозитории и команду координатора не видит.
- PreCompact + PostToolUse (matcher *): hooks/compact_after_dispatch.py —
  откладывает автосжатие, пока работа не роздана исполнителям.

Наряд unit1_common_guard (Astra, шаг 1): тот же сторож ставится и в
~/.codex/hooks.json (Codex читает тот же формат; группа PreToolUse без matcher —
как у orca-status). Запись одна на файл, чужое не трогается, повтор идемпотентен.

Наряд unit 4 (wiring canon): запись хука, найденная по имени файла, но
указывающая на ДРУГОЙ чекаут, обновляется на этот чекаут — устаревший путь
не переживает переустановку молча (check_projects красит такой путь; установка
из исполняющей копии чинит). Чужие записи без имени наших файлов не трогаются.

Бэкап каждого файла до первой правки; --restore удаляет блоки из обоих файлов.
Идемпотентно. Не дублирует код."""
import argparse
import json
import os
import re
import shlex
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOK_INSTRUCTIONS = ROOT / "hooks" / "instructions_check.py"
HOOK_NOISE = ROOT / "hooks" / "noise_rewrite.py"
HOOK_GH_HINT = ROOT / "hooks" / "gh_watch_hint.py"
HOOK_GUARD = ROOT / "hooks" / "no_hidden_agents.py"
HOOK_NO_NAMED = ROOT / "hooks" / "no_named_subagents.py"
HOOK_CRON = ROOT / "hooks" / "session_cron_guard.py"
HOOK_BG_EXIT = ROOT / "hooks" / "background_exit_guard.py"
HOOK_COMPACT = ROOT / "hooks" / "compact_after_dispatch.py"
HOOK_DENY = ROOT / "hooks" / "deny-dangerous.sh"
HOOK_OWNER = ROOT / "hooks" / "owner_question_gate.py"
HOOK_ROLE = ROOT / "hooks" / "orchestrator_role_guard.py"
OWNED_HOOKS = (HOOK_INSTRUCTIONS, HOOK_NOISE, HOOK_GH_HINT, HOOK_GUARD, HOOK_NO_NAMED, HOOK_CRON, HOOK_BG_EXIT, HOOK_COMPACT, HOOK_DENY, HOOK_OWNER, HOOK_ROLE)
# Хуки полос сняты 28.10.2026: переустановка убирает их записи из настроек, где бы они ни лежали.
RETIRED_HOOK_NAMES = (
    "relay_kill_guard.py", "lane_thread_guard.py", "coordinator_card_after_compact.py",
    "worker_lane_contract.py",
)


# Устойчивая форма записи (инцидент 28.10.2026): `python3 <нет файла>` выходит с кодом 2,
# а Claude Code читает код 2 у PreToolUse как блокировку; matcher на все инструменты, и после
# `git pull`, убравшего файл хука, отказывал любой вызов, Edit/Write тоже - починить настройки
# изнутри было нельзя. Теперь файла нет -> код 0 и строка в журнале; файл есть -> `exec python3`,
# код хука (в том числе рабочий отказ, код 2) передаётся без изменений. Без `|| true`.
MISSING_LOG = "${HOME}/.cache/hollywool-hooks/missing.log"
_WRAPPER = (
    'f="$1"; [ -f "$f" ] || { mkdir -p "${HOME}/.cache/hollywool-hooks" 2>/dev/null; '
    'printf "%s %s\\n" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$f" >> "' + MISSING_LOG + '" 2>/dev/null; '
    'exit 0; }; exec python3 "$f"'
)


_WRAPPER_BASH = _WRAPPER.replace('exec python3 "$f"', 'shift; exec bash "$f" "$@"')
_KNOWN_WRAPPERS = {wrapper.replace('exit 0;', f'printf "%s\\\\n" "{fallback}"; exit 0;')
                   for wrapper in (_WRAPPER, _WRAPPER_BASH)
                   for fallback in ('{}', '{\\"decision\\":\\"allow\\"}')}
_KNOWN_WRAPPERS.update((_WRAPPER, _WRAPPER_BASH))


def hook_command(hook_file: Path) -> str:
    """Команда записи хука в устойчивой форме; путь - последний аргумент в одинарных кавычках."""
    path = str(hook_file)
    if "'" in path:
        raise ValueError(f"одинарная кавычка в пути хука: {path}")
    return f"sh -c '{_WRAPPER}' hw-hook '{path}'"


def sh_hook_command(hook_file: Path, *args: str) -> str:
    command = hook_command(hook_file).replace('exec python3 "$f"', 'shift; exec bash "$f" "$@"')
    return command + ''.join(' ' + shlex.quote(arg) for arg in args)


def hook_file_of(command: str) -> Path:
    """Путь файла хука из команды нашей формы (устойчивой или старой `python3 "<путь>"`)."""
    if not isinstance(command, str):
        return Path()
    try:
        parts = shlex.split(command)
        while parts and re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', parts[0]):
            parts.pop(0)
        if (len(parts) >= 5 and Path(parts[0]).name == 'sh' and parts[1] == '-c' and parts[3] == 'hw-hook'
                and parts[2] in _KNOWN_WRAPPERS):
            return Path(parts[4])
        if (len(parts) >= 2 and Path(parts[0]).name in ('python3', 'bash')
                and not parts[1].startswith('-') and 'hooks' in Path(parts[1]).parts):
            return Path(parts[1])
    except (ValueError, IndexError, TypeError):
        pass
    return Path()


def settings_path(home: Path) -> Path:
    return home / ".claude" / "settings.json"


def codex_settings_path(home: Path) -> Path:
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home and home == Path.home():
        return Path(codex_home) / "hooks.json"
    return home / ".codex" / "hooks.json"


def guard_entry() -> dict:
    return {"type": "command", "command": hook_command(HOOK_GUARD), "timeout": 5}


def get_expected_entries() -> list[tuple[str, dict]]:
    return [
        (
            "InstructionsLoaded",
            {
                "hooks": [{
                    "type": "command",
                    "command": hook_command(HOOK_INSTRUCTIONS),
                    "timeout": 15
                }]
            }
        ),
        (
            "PreToolUse",
            {
                "matcher": "Bash",
                "hooks": [{
                    "type": "command",
                    "command": hook_command(HOOK_NOISE),
                    "timeout": 5
                }]
            }
        ),
        (
            "PreToolUse",
            {
                "matcher": "Bash",
                "hooks": [guard_entry()]
            }
        ),
        ("PreToolUse", {"matcher": "Bash", "hooks": [{"type": "command", "command": hook_command(HOOK_GH_HINT), "timeout": 5}]}),
        ("PreToolUse", {"matcher": "Agent", "hooks": [{"type": "command", "command": hook_command(HOOK_NO_NAMED), "timeout": 5}]}),
        # CronCreate дальше 2 часов не срабатывает (замер 21.12.2026):
        # отказ с заменой на systemd-run. Только Claude - у Codex и AGY
        # инструмента CronCreate нет, в их настройки запись не ставится.
        ("PreToolUse", {"matcher": "CronCreate", "hooks": [{"type": "command", "command": hook_command(HOOK_CRON), "timeout": 5}]}),
        # Фоновая команда с хвостом `; echo rc=$?` прячет код работы (замер 21.12.2026).
        # Только Claude: поле run_in_background есть у его Bash.
        ("PreToolUse", {"matcher": "Bash", "hooks": [{"type": "command", "command": hook_command(HOOK_BG_EXIT), "timeout": 5}]}),
        ("PreToolUse", {"matcher": "Bash", "hooks": [{"type": "command", "command": sh_hook_command(HOOK_DENY), "timeout": 5}]}),
        ("PreToolUse", {"matcher": "AskUserQuestion|ExitPlanMode", "hooks": [{"type": "command", "command": hook_command(HOOK_OWNER), "timeout": 5}]}),
        ("PreToolUse", {"matcher": "Write|Edit|MultiEdit|NotebookEdit", "hooks": [{"type": "command", "command": hook_command(HOOK_ROLE), "timeout": 5}]}),
        # «Сначала раздать, потом сжиматься»: PreCompact без matcher (matcher у
        # этого события не применяется), PostToolUse на все инструменты.
        ("PreCompact", {"hooks": [{"type": "command", "command": hook_command(HOOK_COMPACT), "timeout": 10}]}),
        ("PostToolUse", {"matcher": "*", "hooks": [{"type": "command", "command": hook_command(HOOK_COMPACT), "timeout": 5}]}),
    ]


def _backup(path: Path) -> Path | None:
    if not path.exists():
        return None
    backup = path.with_name(
        f"{path.name}.contour-bak-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    )
    counter = 0
    candidate = backup
    while candidate.exists():
        counter += 1
        candidate = backup.with_name(f"{backup.name}-{counter}")
    shutil.copy2(path, candidate)
    return candidate


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".contour-tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _load_object(path: Path) -> tuple[dict | None, dict | None]:
    """(data, error): JSON-объект файла или ошибка для отчёта. Пустой/нет файла -> {}."""
    if not path.exists():
        return {}, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("не объект")
    except (OSError, UnicodeError, ValueError):
        return None, {"ok": False, "error": f"{path}: не читается как JSON-объект - операция отменена"}
    return data, None


def _is_retired(command: str) -> bool:
    """Команда запускает снятый хук: имя файла целиком, а не подстрока чужого имени."""
    return hook_file_of(command).name in RETIRED_HOOK_NAMES


def _prune_retired(hooks: dict) -> bool:
    """Убрать из настроек записи снятых хуков (полосы); пустые группы и события уходят."""
    removed = False
    for event in tuple(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        cleaned = []
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                kept = [h for h in group["hooks"]
                        if not (isinstance(h, dict) and _is_retired(str(h.get("command", ""))))]
                if len(kept) != len(group["hooks"]):
                    group["hooks"] = kept
                    removed = True
                    if not kept:
                        continue
            cleaned.append(group)
        if len(cleaned) != len(groups):
            hooks[event] = cleaned
            removed = True
        if not hooks[event]:
            del hooks[event]
    return removed


def _merge_claude(home: Path) -> dict:
    sp = settings_path(home)
    sp.parent.mkdir(parents=True, exist_ok=True)
    data, error = _load_object(sp)
    if error:
        return error
    hooks = data.setdefault("hooks", {})
    entries = get_expected_entries()
    changed = _prune_retired(hooks)

    # 1. InstructionsLoaded
    inst_event, inst_block = entries[0]
    existing = hooks.get(inst_event)
    inst_list = hooks.setdefault(inst_event, [])
    expected_inst_cmd = hook_command(HOOK_INSTRUCTIONS)
    inst_group = next((g for g in inst_list if isinstance(g, dict) and any(
        isinstance(h, dict) and hook_file_of(h.get("command", "")).name == HOOK_INSTRUCTIONS.name
        for h in g.get("hooks", []))), None)
    if inst_group is None:
        inst_list.append(inst_block)
        changed = True
    else:  # обновляется только наш элемент, соседние чужие хуки группы остаются
        for i, h in enumerate(inst_group["hooks"]):
            if isinstance(h, dict) and hook_file_of(h.get("command", "")).name == HOOK_INSTRUCTIONS.name \
                    and h.get("command") != expected_inst_cmd:
                inst_group["hooks"][i] = inst_block["hooks"][0]
                changed = True

    # 2. PreToolUse (Bash): шумоподавитель (если есть в чекауте) и сторож
    # lane-пути (обязателен). Каждый — одной записью в Bash-группе, без
    # дубликатов; запись с именем нашего файла, но путём в другой чекаут,
    # обновляется на этот чекаут (unit 4).
    for pre_event, pre_block in entries[1:]:
        if pre_event != "PreToolUse":
            continue
        hook_file = hook_file_of(pre_block["hooks"][0]["command"])
        if hook_file == HOOK_NOISE and not HOOK_NOISE.is_file():
            continue
        expected_hook = pre_block["hooks"][0]
        expected_cmd = expected_hook["command"]
        pre_list = hooks.setdefault(pre_event, [])
        matcher = pre_block.get("matcher")
        target_group = next((g for g in pre_list if isinstance(g, dict) and g.get("matcher", "") == matcher), None)
        if target_group is None:
            target_group = dict(pre_block, hooks=[])
            pre_list.append(target_group)
            changed = True
        found = False
        for group in (target_group,):
            if not isinstance(group, dict):
                continue
            for idx, hook in enumerate(group.get("hooks", [])):
                if isinstance(hook, dict) and hook_file_of(hook.get("command", "")).name == hook_file.name:
                    found = True
                    if hook.get("command") != expected_cmd:
                        group["hooks"][idx] = expected_hook
                        changed = True
        if found:
            continue
        target_group.setdefault("hooks", []).append(expected_hook)
        changed = True

    for event, block in entries:
        if event in ("InstructionsLoaded", "PreToolUse"):
            continue
        group_list = hooks.setdefault(event, [])
        # Ключа «matcher» у события может не быть (PreCompact) — сравниваем
        # нормализованно, иначе группа без matcher дублировалась бы на каждом merge.
        matcher = block.get("matcher", "")
        group = next((g for g in group_list if isinstance(g, dict) and g.get("matcher", "") == matcher), None)
        if group is None:
            group_list.append(block)
            changed = True
            continue
        expected_hook = block["hooks"][0]
        hook_name = hook_file_of(expected_hook["command"]).name
        idx = next((i for i, h in enumerate(group.get("hooks", [])) if isinstance(h, dict) and hook_file_of(h.get("command", "")).name == hook_name), None)
        if idx is None:
            group.setdefault("hooks", []).append(expected_hook)
            changed = True
        elif group["hooks"][idx].get("command") != expected_hook["command"]:
            group["hooks"][idx] = expected_hook
            changed = True

    if not changed:
        return {"ok": True, "already": True, "backup": None}

    backup = _backup(sp)
    _write_json(sp, data)
    return {"ok": True, "already": False, "updated": bool(existing),
            "backup": str(backup) if backup else None}


def _merge_codex(home: Path) -> dict:
    """Тот же сторож в ~/.codex/hooks.json: группа PreToolUse без matcher.

    Чужие группы и хуки сохраняются; повтор ничего не меняет; запись с именем
    сторожа, но путём в другой чекаут, обновляется на этот чекаут (unit 4).
    Без записи в hooks.json канал Codex гейт не видит — ровно та же дыра,
    что была у Claude.
    """
    sp = codex_settings_path(home)
    sp.parent.mkdir(parents=True, exist_ok=True)
    data, error = _load_object(sp)
    if error:
        return error
    hooks = data.setdefault("hooks", {})
    pruned = _prune_retired(hooks)
    pre_list = hooks.setdefault("PreToolUse", [])
    changed = pruned
    files = (HOOK_GUARD, HOOK_DENY, HOOK_GH_HINT, HOOK_ROLE, HOOK_OWNER)
    expected = [{"type": "command", "command": sh_hook_command(f) if f == HOOK_DENY else hook_command(f), "timeout": 5} for f in files]
    names = {f.name for f in files}
    target = next((g for g in pre_list if not g.get("matcher")), None)
    if target is None:
        target = {"hooks": []}
        pre_list.append(target)
        changed = True
    for group in pre_list[:]:
        old = group["hooks"]
        kept = [h for h in old if hook_file_of(h.get("command", "")).name not in names]
        if group is target:
            new = kept + expected
        else:
            new = kept
        if new != old:
            group["hooks"] = new
            changed = True
            if group is not target and not new:
                pre_list.remove(group)
    if not changed:
        return {"ok": True, "already": True, "backup": None}
    backup = _backup(sp)
    _write_json(sp, data)
    return {"ok": True, "already": False, "updated": True,
            "backup": str(backup) if backup else None}


def _merge_agy(home: Path) -> dict:
    path = home / ".gemini" / "config" / "hooks.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data, error = _load_object(path)
    if error:
        return error
    def entry(file, *args, session=False):
        command = sh_hook_command(file, *args) if file == HOOK_DENY else hook_command(file)
        fallback = '{}' if session else '{\\"decision\\":\\"allow\\"}'
        command = command.replace('exit 0;', f'printf "%s\\\\n" "{fallback}"; exit 0;')
        return {"type": "command", "command": "HW_HOOK_FORMAT=antigravity " + command, "timeout": 15 if session else 5}
    expected = {
        "SessionStart": [entry(HOOK_INSTRUCTIONS, session=True)],
        "PreToolUse": [
            {"matcher": "run_command", "hooks": [entry(HOOK_DENY, "antigravity"), entry(HOOK_GUARD), entry(HOOK_NOISE), entry(HOOK_GH_HINT)]},
            {"matcher": "write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content", "hooks": [entry(HOOK_ROLE)]},
            {"matcher": "ask_question", "hooks": [entry(HOOK_OWNER)]},
        ],
    }
    foreign = _agy_foreign(data.get("hollywool-guards", {}))
    for event, entries in foreign.items():
        if event == "SessionStart":
            expected[event].extend(entries)
        elif event == "PreToolUse":
            expected[event].extend(entries)
        else:
            expected[event] = entries
    if data.get("hollywool-guards") == expected:
        return {"ok": True, "already": True, "backup": None}
    backup = _backup(path)
    data["hollywool-guards"] = expected
    _write_json(path, data)
    return {"ok": True, "already": False, "backup": str(backup) if backup else None}


def _agy_foreign(guards: dict) -> dict:
    if not isinstance(guards, dict):
        return {}
    names = {file.name for file in OWNED_HOOKS} | set(RETIRED_HOOK_NAMES)
    def foreign(hook):
        if not isinstance(hook, dict):
            return True
        command = hook.get("command", "")
        if isinstance(command, str) and command.startswith("/") and Path(command).name in RETIRED_HOOK_NAMES and " " not in command:
            return False
        return hook_file_of(command).name not in names
    result = {}
    for event, entries in guards.items():
        if event == "SessionStart" and isinstance(entries, list):
            kept = [hook for hook in entries if foreign(hook)]
        elif event == "PreToolUse" and isinstance(entries, list):
            kept = []
            for group in entries:
                if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                    kept.append(group)
                    continue
                hooks = [hook for hook in group["hooks"] if foreign(hook)]
                if hooks or not group["hooks"]:
                    kept.append({**group, "hooks": hooks})
        else:
            kept = entries
        if kept:
            result[event] = kept
    return result


def _valid_events(events, agy=False):
    if not isinstance(events, dict) or any(not isinstance(entries, list) for entries in events.values()):
        return False
    for event, entries in events.items():
        for entry in entries:
            if not isinstance(entry, dict) or ('command' in entry and not isinstance(entry['command'], str)):
                return False
            if event == 'PreToolUse' and 'hooks' not in entry:
                return False
            if (not agy or event != 'SessionStart') and 'hooks' in entry:
                if not isinstance(entry['hooks'], list) or any(
                    not isinstance(h, dict) or ('command' in h and not isinstance(h['command'], str))
                    for h in entry['hooks']
                ):
                    return False
    return True


def merge(home: Path) -> dict:
    agy_path = home / ".gemini/config/hooks.json"
    for path in (settings_path(home), codex_settings_path(home), agy_path):
        data, error = _load_object(path)
        if error:
            return error
        agy = path == agy_path
        key = 'hollywool-guards' if agy else 'hooks'
        if not _valid_events(data.get(key, {}), agy=agy):
            return {"ok": False, "error": f"{path}: некорректные события {key}"}
    for required in (HOOK_INSTRUCTIONS, HOOK_GUARD, HOOK_NO_NAMED):
        if not required.is_file():
            return {"ok": False, "error": f"файл хука не найден в чекауте: {required} - регистрация отменена"}
    claude = _merge_claude(home)
    if not claude.get("ok"):
        return claude
    codex = _merge_codex(home)
    if not codex.get("ok"):
        return codex
    agy = _merge_agy(home)
    if not agy.get("ok"):
        return agy
    return {
        "ok": True,
        "already": all(r.get("already") for r in (claude, codex, agy)),
        "updated": bool(claude.get("updated")) or bool(codex.get("updated")),
        "backup": claude.get("backup") or codex.get("backup") or agy.get("backup"),
    }


def _restore_claude(home: Path) -> dict:
    sp = settings_path(home)
    if not sp.exists():
        return {"ok": False, "error": "settings.json нет"}
    data, error = _load_object(sp)
    if error:
        return error

    removed = False
    hooks = data.get("hooks")
    if isinstance(hooks, dict):
        removable = tuple(hook.name for hook in OWNED_HOOKS)
        for event in tuple(hooks):
            groups = hooks[event]
            if not isinstance(groups, list):
                continue
            for group in groups:
                if isinstance(group, dict):
                    before = len(group.get("hooks", []))
                    group["hooks"] = [h for h in group.get("hooks", []) if not (isinstance(h, dict) and hook_file_of(h.get("command", "")).name in removable)]
                    removed |= len(group["hooks"]) != before
            hooks[event] = [g for g in groups if not isinstance(g, dict) or g.get("hooks")]
            if not hooks[event]:
                del hooks[event]

    if removed:
        _write_json(sp, data)

    backups = sorted(sp.parent.glob("settings.json.contour-bak-*"))
    return {"ok": True, "removed": removed, "backups": len(backups)}


def _restore_codex(home: Path) -> dict | None:
    sp = codex_settings_path(home)
    if not sp.exists():
        return None
    data, error = _load_object(sp)
    if error:
        return error
    hooks = data.get("hooks")
    if not isinstance(hooks, dict) or "PreToolUse" not in hooks:
        return
    removed = False
    kept = []
    for group in hooks["PreToolUse"]:
        if not isinstance(group, dict):
            kept.append(group)
            continue
        before = len(group.get("hooks", []))
        group["hooks"] = [h for h in group.get("hooks", [])
                          if not (isinstance(h, dict) and hook_file_of(h.get("command", "")).name in {file.name for file in (HOOK_GUARD, HOOK_DENY, HOOK_GH_HINT, HOOK_ROLE, HOOK_OWNER)})]
        if len(group.get("hooks", [])) != before:
            removed = True
        if group.get("hooks"):
            kept.append(group)
    hooks["PreToolUse"] = kept
    if not hooks["PreToolUse"]:
        del hooks["PreToolUse"]
    if removed:
        _write_json(sp, data)


def restore(home: Path) -> dict:
    path = home / ".gemini" / "config" / "hooks.json"
    data, error = _load_object(path)
    if error:
        return error
    if not _valid_events(data.get("hollywool-guards", {}), agy=True):
        return {"ok": False, "error": f"{path}: некорректный hollywool-guards"}
    for settings in (settings_path(home), codex_settings_path(home)):
        settings_data, error = _load_object(settings)
        if error:
            return error
        if not _valid_events(settings_data.get('hooks', {}), agy=False):
            return {"ok": False, "error": f"{settings}: некорректный hooks"}
    report = _restore_claude(home)
    if not report.get("ok") and settings_path(home).exists():
        return report
    error = _restore_codex(home)
    if error:
        return error
    if "hollywool-guards" in data:
        foreign = _agy_foreign(data["hollywool-guards"])
        _backup(path)
        if foreign:
            data["hollywool-guards"] = foreign
        else:
            del data["hollywool-guards"]
        _write_json(path, data)
    return report


def install_git_hook() -> dict:
    """Симлинк <git hooks>/post-merge -> install/post-merge.sh этого чекаута (идемпотентно).

    Чужой post-merge (не наш симлинк) не перезаписывается. Каталог хуков берёт git
    (учитывает core.hooksPath), общий для основной копии и её worktree; сам скрипт
    срабатывает только в основной копии."""
    import subprocess
    src = ROOT / "install" / "post-merge.sh"
    r = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--git-path", "hooks"],
                       capture_output=True, text=True)
    if r.returncode != 0 or not src.is_file():
        return {"ok": False, "error": "не git-чекаут или нет install/post-merge.sh"}
    hooks_dir = Path(r.stdout.strip())
    if not hooks_dir.is_absolute():
        hooks_dir = ROOT / hooks_dir
    dst = hooks_dir / "post-merge"
    g = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--absolute-git-dir", "--git-common-dir"],
                       capture_output=True, text=True).stdout.splitlines()
    if len(g) != 2 or Path(g[0]).resolve() != (ROOT / g[1]).resolve():  # абсолютный g[1] побеждает ROOT
        return {"ok": False, "error": "это worktree, а не основная копия: общий хук на временное дерево не ставится"}
    if dst.is_symlink() and dst.resolve() == src.resolve():
        return {"ok": True, "already": True, "path": str(dst)}
    if dst.exists() or dst.is_symlink():
        wts = subprocess.run(["git", "-C", str(ROOT), "worktree", "list", "--porcelain"],
                             capture_output=True, text=True).stdout.splitlines()
        mine = {Path(w[len("worktree "):]) / "install" / "post-merge.sh" for w in wts if w.startswith("worktree ")}
        ours = dst.is_symlink() and Path(os.readlink(dst)) in mine  # наш симлинк: на post-merge.sh этого репо
        if not ours:
            return {"ok": False, "error": f"{dst} уже занят чужим хуком - не перезаписан"}
        dst.unlink()  # наш же симлинк на другой чекаут/битый
    hooks_dir.mkdir(parents=True, exist_ok=True)
    dst.symlink_to(src)
    return {"ok": True, "already": False, "path": str(dst)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="install/register_hook")
    ap.add_argument("--restore", action="store_true")
    ap.add_argument("--install-git-hook", action="store_true",
                    help="поставить git post-merge, переустанавливающий записи после git pull")
    ap.add_argument("--home", default=str(Path.home()))
    a = ap.parse_args(argv)
    rep = restore(Path(a.home)) if a.restore else merge(Path(a.home))
    if a.install_git_hook and not a.restore:
        rep["git_hook"] = install_git_hook()
    print(json.dumps(rep, ensure_ascii=False))
    return 0 if rep.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
