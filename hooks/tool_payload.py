#!/usr/bin/env python3
"""Единая нормализация payload'ов хуков: Claude, Codex, pi — один путь.

Зачем. Гейт `no_hidden_agents.py` читал только форму Claude
(`tool_input.command`) и для всякой другой формы видел пустую команду, то есть
пропускал запуск. Формы разошлись:

  Claude  `{"tool_name": "Bash", "tool_input": {"command": "…"}}`
  Codex   `{"tool_name": "exec_command", "tool_input": {"cmd": "…"}}`
  pi      `{"toolName": "bash", "input": {"command": "…"}}` (событие `tool_call`)

Плюс питон-хуку могли дать `CommandLine` (иначе звали носители). Нормализатор
сводит их в одно: `normalize(payload) -> Payload(command, shell, malformed)`.

Правило отказа. «Не разобрал форму» — не «разреши»: `shell=True, command=None`
значит, что инструмент-launcher был, а команды в payload нет — гейт обязан
отказать. Явно не-tool событие (нет `tool_name`, нет `tool_input`, нет поля
команды) — не наша забота, пропускаем.

Модуль без `__main__`: это разделяемый разбор, а не хук.
"""

from __future__ import annotations

import os
import re
from typing import Any

from hook_command_text import command_text

# Имена инструментов, несущих команду оболочки. Регистр и префикс провайдера
# (`openai.exec_command`) не важны: берём последний сегмент после точки.
SHELL_TOOL_NAMES = frozenset({
    "bash",
    "exec_command",
    "shell",
    "local_shell",
    "run_command",
    "command_execution",
    "terminal",
})

# Поля команды. `command` — Claude/pi, `cmd` — Codex, `CommandLine` — прежняя
# конвенция носителей.
COMMAND_KEYS = ("command", "cmd", "CommandLine", "command_line")
_TOOL_KEYS = ("tool_name", "toolName", "tool")
_CONTAINER_KEYS = ("tool_input", "toolInput", "input", "args")


class Payload:
    """Разобранный payload: команда, признак shell-инструмента, признак мусора."""

    __slots__ = ("command", "shell", "malformed")

    def __init__(self, command: str | None, shell: bool, malformed: bool) -> None:
        self.command = command
        self.shell = shell
        self.malformed = malformed

    def __repr__(self) -> str:  # pragma: no cover - отладка
        return f"Payload(command={self.command!r}, shell={self.shell}, malformed={self.malformed})"


def is_agy_payload(payload: Any) -> bool:
    return os.environ.get("HW_HOOK_FORMAT") == "antigravity" or (
        isinstance(payload, dict) and "toolCall" in payload
    )


def format_pretool_deny(payload: Any, reason: str) -> dict[str, str] | None:
    if is_agy_payload(payload):
        return {"decision": "deny", "reason": reason}
    return None


def format_pretool_rewrite(payload: Any, command: str) -> dict[str, Any] | None:
    if is_agy_payload(payload):
        return {"decision": "allow", "overwrite": {"CommandLine": command}}
    return None


def _tool_name(payload: dict[str, Any]) -> str | None:
    if is_agy_payload(payload):
        call = payload.get("toolCall")
        name = call.get("name") if isinstance(call, dict) else None
        return name if isinstance(name, str) and name else None
    for key in _TOOL_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _command_field(container: Any) -> tuple[bool, str | None]:
    """(поле команды есть?, значение или None если тип не строка)."""
    if not isinstance(container, dict):
        return False, None
    for key in COMMAND_KEYS:
        if key in container:
            value = container[key]
            return True, value if isinstance(value, str) else None
    return False, None


def normalize(payload: Any) -> Payload:
    """Свести payload Claude/Codex/pi к одной форме перед проверкой политики."""
    if not isinstance(payload, dict):
        return Payload(None, False, True)

    if is_agy_payload(payload):
        call = payload.get("toolCall")
        if (not isinstance(call, dict) or not isinstance(call.get("name"), str)
                or not call["name"].strip() or not isinstance(call.get("args"), dict)):
            return Payload(None, False, True)

    tool = _tool_name(payload)
    shell = tool is not None and tool.split(".")[-1].lower() in SHELL_TOOL_NAMES

    found = False
    command: str | None = None
    if is_agy_payload(payload):
        args = payload["toolCall"]["args"]
        found = "CommandLine" in args
        value = args.get("CommandLine")
        command = value if isinstance(value, str) else None
    else:
        for key in _CONTAINER_KEYS:
            if key in payload:
                found, command = _command_field(payload[key])
                if found:
                    break
    if not found and not is_agy_payload(payload):
        found, command = _command_field(payload)
    if command is not None:
        return Payload(command, shell=shell, malformed=False)

    looks_like_tool_call = found or shell or any(
        key in payload for key in _CONTAINER_KEYS
    )
    if not looks_like_tool_call:
        return Payload(None, shell=shell, malformed=False)  # не tool-событие
    if tool is not None and not shell and not found:
        # Известный не-shell инструмент (Write/Read/…): команды у него нет.
        return Payload(None, shell=False, malformed=False)
    # Shell-инструмент без команды, поле команды не строкой или чужое поле —
    # доказать неагентность нельзя: отказ, а не пропуск.
    return Payload(None, shell=shell, malformed=True)


# --- Исполняемые файлы команд: basename после безопасной токенизации ------------


def _clean_token(token: str) -> str:
    return token.strip("'\"();{}\\").rstrip("/")


def command_basenames(command: str) -> list[str]:
    """basename первого слова каждой команды: данные, кавычки и heredoc не в счёт.

    `/usr/local/bin/pi --provider deepseek` даёт `pi`: путь не спасает от запрета.
    """
    names: list[str] = []
    for segment in command_text(command).splitlines():
        segment = segment.strip()
        if not segment:
            continue
        token = re.split(r"[\s;|&]+", segment)[0]
        cleaned = _clean_token(token)
        if cleaned:
            names.append(os.path.basename(cleaned))
    return names
