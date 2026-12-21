#!/usr/bin/env python3
"""install/wire_jev_route.py — один хук маршрута скиллов Jev во все CLI.

Одна и та же запись UserPromptSubmit (команда — скрипт из дома агентов по
лестнице ~/.config/hollywool-agents/home) ставится в:
- ~/.claude/settings.json  (ключ hooks.UserPromptSubmit)
- ~/.codex/hooks.json      (тот же формат)
- ~/.grok/hooks/jev-route.json (отдельный файл, grok читает каталог)
Antigravity (agy) требует JSON-ответ: в ~/.gemini/config/hooks.json ставится
именованная группа jev-route с PreInvocation-хуком того же скрипта под
JEV_HOOK_FORMAT=antigravity (формат файла: имя → событие → список хуков,
protojson-поля; Orca уже держит там группу orca-status — она не трогается).
Hermes — плагин orchestration/jev/hermes_jev (симлинк из карты bootstrap в
~/.hermes/plugins/hollywool-jev): имя hollywool-jev вписывается в
plugins.enabled файла ~/.hermes/config.yaml — без этой записи Hermes грузит
плагин статусом «not enabled» и его pre_llm_call не подписывается. Правка
текстовая (без YAML-библиотеки): строка списка или маркерный блок, чужие ключи
и комментарии не трогаем. Идемпотентно: запись узнаётся по имени, второй запуск
ничего не меняет. --restore снимает всё. --home для тестов."""
import argparse
import json
from pathlib import Path

COMMAND = 'python3 "$HOME/.config/hollywool-agents/home/orchestration/jev/skill_route_hook.py"'
AGY_COMMAND = ('JEV_HOOK_FORMAT=antigravity python3 '
               '"$HOME/.config/hollywool-agents/home/orchestration/jev/skill_route_hook.py"')
ENTRY = {"hooks": [{"type": "command", "command": COMMAND, "timeout": 10}]}
EVENT = "UserPromptSubmit"
AGY_NAME = "jev-route"
AGY_EVENT = "PreInvocation"
HERMES_PLUGIN = "hollywool-jev"
HERMES_BLOCK_BEGIN = "# hollywool-jev-route begin"
HERMES_BLOCK_END = "# hollywool-jev-route end"
HERMES_BLOCK = """{begin}
plugins:
  enabled:
    - {name}
{end}
"""


def targets(home: Path) -> list[Path]:
    return [home / ".claude" / "settings.json",
            home / ".codex" / "hooks.json",
            home / ".grok" / "hooks" / "jev-route.json"]


def agy_target(home: Path) -> Path:
    return home / ".gemini" / "config" / "hooks.json"


def hermes_target(home: Path) -> Path:
    return home / ".hermes" / "config.yaml"


def _load(path: Path) -> dict:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8") or "{}")


def _has(groups: list) -> bool:
    return any(h.get("command") == COMMAND
               for g in groups for h in g.get("hooks", []))


def wire(path: Path, restore: bool) -> str:
    data = _load(path)
    hooks = data.setdefault("hooks", {})
    groups = hooks.setdefault(EVENT, [])
    if restore:
        if not _has(groups):
            return "нет записи"
        hooks[EVENT] = [g for g in groups if not _has([g])]
    else:
        if _has(groups):
            return "уже есть"
        groups.append(ENTRY)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return "снято" if restore else "поставлено"


def wire_agy(path: Path, restore: bool) -> str:
    """Группа jev-route → PreInvocation в hooks.json Antigravity (имена групп
    произвольны, как orca-status); чужие группы не трогаем."""
    data = _load(path)
    group = data.get(AGY_NAME) if isinstance(data.get(AGY_NAME), dict) else None
    entries = group.get(AGY_EVENT, []) if group else []
    has = any(h.get("command") == AGY_COMMAND for h in entries
              if isinstance(h, dict))
    if restore:
        if not has:
            return "нет записи"
        kept = [h for h in entries if not (isinstance(h, dict) and h.get("command") == AGY_COMMAND)]
        if kept:
            data[AGY_NAME][AGY_EVENT] = kept
        else:
            del data[AGY_NAME][AGY_EVENT]
            if not data[AGY_NAME]:
                del data[AGY_NAME]
    else:
        if has:
            return "уже есть"
        data.setdefault(AGY_NAME, {}).setdefault(AGY_EVENT, []).append(
            {"type": "command", "command": AGY_COMMAND, "timeout": 10})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return "снято" if restore else "поставлено"


def wire_hermes(path: Path, restore: bool) -> str:
    """Имя плагина hollywool-jev в plugins.enabled файла config.yaml Hermes
    (текст, без yaml). Есть ключ plugins.enabled — вписываем/снимаем строку
    списка; нет раздела plugins: — добавляем/снимаем маркерный блок. Чужие
    строки и комментарии не трогаем. Без записи в enabled Hermes держит
    плагин статусом «not enabled» и pre_llm_call не подписывается."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines(keepends=True)
    has_block = HERMES_BLOCK_BEGIN in text
    item = next((i for i, line in enumerate(lines)
                 if line.strip() == f"- {HERMES_PLUGIN}"), None)
    if restore:
        if has_block:
            begin = text.index(HERMES_BLOCK_BEGIN)
            end = text.index(HERMES_BLOCK_END) + len(HERMES_BLOCK_END)
            new = text[:begin].rstrip("\n")
            tail = text[end:].lstrip("\n")
            path.write_text((new + "\n" + tail) if tail else new + "\n", encoding="utf-8")
            return "снято"
        if item is None:
            return "нет записи"
        del lines[item]
        path.write_text("".join(lines), encoding="utf-8")
        return "снято"
    if item is not None or has_block:
        return "уже есть"
    key = next((i for i, line in enumerate(lines)
                if line.rstrip() == "plugins:"), None)
    if key is not None:
        enabled = next((j for j in range(key + 1, len(lines))
                        if lines[j].lstrip().startswith("enabled:")), None)
        if enabled is None:
            return "REFUSE: в plugins: нет enabled: — плагин не включён"
        line = lines[enabled]
        indent = " " * (len(line) - len(line.lstrip()) + 2)
        lines[enabled] = line.replace("[]", "").rstrip("\n") + "\n" if "[]" in line else line
        lines.insert(enabled + 1, f"{indent}- {HERMES_PLUGIN}\n")
        path.write_text("".join(lines), encoding="utf-8")
        return "поставлено"
    block = HERMES_BLOCK.format(begin=HERMES_BLOCK_BEGIN, end=HERMES_BLOCK_END,
                                name=HERMES_PLUGIN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip("\n") + ("\n\n" if text.strip() else "") + block,
                    encoding="utf-8")
    return "поставлено"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--restore", action="store_true")
    ap.add_argument("--home", default=str(Path.home()))
    args = ap.parse_args()
    home = Path(args.home)
    plan = [(path, wire) for path in targets(home)]
    plan.append((agy_target(home), wire_agy))
    plan.append((hermes_target(home), wire_hermes))
    for path, wire_fn in plan:
        print(f"{path}: {wire_fn(path, args.restore)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
