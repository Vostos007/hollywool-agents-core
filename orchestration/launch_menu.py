#!/usr/bin/env python3
"""Меню запуска моделей: вид roster.yaml и проверка безопасной команды запуска.

Нейтральное место для таблицы `LAUNCH` ({id: (launch, proof, effort_flag)}),
которую читает `jev.dispatch`. Команды запуска —
обычные аргументы клиента, без обхода подтверждений и песочницы.
"""
from __future__ import annotations

import importlib.util
import re
import shlex
from collections.abc import Mapping
from pathlib import Path


class LaunchError(RuntimeError):
    """Реестр запуска не читается."""


SUPPORTED_LAUNCH_CLIENTS = frozenset({
    "codex", "claude", "pi", "opencode", "opencode2", "agy", "cursor-agent",
})
# This is an argv schema, not a generic shell/security parser. The launcher owns
# these static roster recipes; unsupported options need explicit reviewed support.
LAUNCH_VALUE_OPTIONS = {
    "codex": {"--model", "-c"},
    "claude": {"--model"},
    "pi": {"--provider", "--model", "--thinking"},
    "opencode": {"-m", "--variant"},
    "opencode2": set(),
    "agy": {"--model"},
    "cursor-agent": {"--model", "--mode"},
}

# Existing environment splitting is retained for scoped non-launch commands.
ENV_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")


def split_env_prefix(command: str) -> tuple[list[str], list[str]]:
    """Ведущие VAR=VALUE и остаток команды — один разбор на всех потребителей.

    Возврат 5, Objective 20: разбор уже жил в `launch_client` (сверка агента);
    второй не пишется — префикс нужен и `scoped`, чтобы поставить переменные
    ПЕРЕД обёрткой запуска.
    """
    tokens = command.split()
    envs: list[str] = []
    while tokens and ENV_ASSIGN_RE.match(tokens[0]):
        envs.append(tokens.pop(0))
    return envs, tokens


def launch_client(command: str) -> str:
    """Исполняемый файл запуска: первое слово команды без ведущих VAR=VALUE."""
    tokens = split_env_prefix(command)[1]
    return Path(tokens[0]).name if tokens else ""



def launch_roster_path() -> Path:
    """roster.yaml ЭТОГО чекаута: меню запуска едет вместе с кодом, который его читает
    (наряд agents-brief-template-and-dynamic-models)."""
    return Path(__file__).resolve().parents[1] / "roster.yaml"


def _roster_parser_module():
    """Парсер реестра чекаута (install/roster.py) — второй копии разбора нет."""
    source = Path(__file__).resolve().parents[1] / "install" / "roster.py"
    spec = importlib.util.spec_from_file_location("hollywool_agents_roster_launch", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def launch_models() -> list[dict]:
    """Записи моделей roster.yaml в порядке файла; битый реестр — LaunchError."""
    module = _roster_parser_module()
    source = launch_roster_path()
    try:
        data = module.parse_roster(source.read_text(encoding="utf-8"))
    except (OSError, module.RosterError) as exc:
        raise LaunchError(f"реестр {source} не читается: {exc}") from exc
    return data.get("models") or []



def load_launch_menu(path: Path) -> dict[str, tuple[str, str, str | None]]:
    """{id: (launch, proof, effort_flag)} реестра по пути; записи без launch:
    пропускаются — «запуск не описан» (предупреждение launch_roster_gaps)."""
    module = _roster_parser_module()
    try:
        data = module.parse_roster(Path(path).read_text(encoding="utf-8"))
    except (OSError, module.RosterError) as exc:
        raise LaunchError(f"реестр {path} не читается: {exc}") from exc
    return {
        model["id"]: (
            model["launch"],
            model.get("proof") or model["id"],
            model.get("effort_flag") or None,
        )
        for model in data.get("models") or []
        if isinstance(model.get("launch"), str) and model["launch"]
    }


class LaunchMenu(Mapping):
    """LAUNCH — вид roster.yaml (наряд agents-brief-template-and-dynamic-models):
    {id: (launch, proof, effort_flag)} из реестра. Имя и форма кортежа прежние —
    имя и форма кортежа - контракт потребителей.
    Запись без launch: в меню не попадает — «запуск не описан» (прежнее
    предупреждение launch_roster_gaps остаётся). proof — литерал строки состояния
    либо регэксп (строка с бэкслэшем), effort_flag — шаблон или None."""

    def __init__(self) -> None:
        self._data: dict[str, tuple[str, str, str | None]] | None = None

    def _entries(self) -> dict[str, tuple[str, str, str | None]]:
        if self._data is None:
            self._data = load_launch_menu(launch_roster_path())
        return self._data

    def __getitem__(self, key: str) -> tuple[str, str, str | None]:
        return self._entries()[key]

    def __iter__(self):
        return iter(self._entries())

    def __len__(self) -> int:
        return len(self._entries())

    def __repr__(self) -> str:
        return f"LaunchMenu({self._entries()!r})"


LAUNCH = LaunchMenu()



def launch_policy_issues(command: str) -> tuple[str, ...]:
    """Validate a supported normal client recipe without altering its arguments.

    Reject environment overrides, shell syntax, permission options and unknown
    wrappers. This does not attest the user's global configuration or credentials.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        return ("invalid quoting",)
    if not tokens:
        return ("empty command",)
    client = tokens[0]
    if client not in SUPPORTED_LAUNCH_CLIENTS:
        return (f"unsupported safe client: {client}",)
    options = LAUNCH_VALUE_OPTIONS[client]
    i = 1
    while i < len(tokens):
        option = tokens[i]
        if option not in options or i + 1 >= len(tokens):
            return (f"unsupported safe option: {option}",)
        value = tokens[i + 1]
        if not re.fullmatch(r"[A-Za-z0-9_.:/=+-]+", value) or value.startswith("-"):
            return (f"invalid value for {option}",)
        if option == "--mode" and value != "ask":
            return ("only existing read-only ask mode is supported",)
        if option == "-c" and not re.fullmatch(
            r"model_reasoning_effort=(minimal|low|medium|high|xhigh)", value
        ):
            return ("only model reasoning effort override is supported",)
        i += 2
    return ()
