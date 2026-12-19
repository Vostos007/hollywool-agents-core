"""Плагин Hermes (J4): маршрут скиллов Jev на первом ходу сессии.

`pre_llm_call` — единственное событие Hermes, чей возврат добавляет контекст
(«{"context": …}»). Работа делегируется тому же `skill_route_hook.py`, что и
shell-хук: подпроцесс `python3 -m orchestration.jev.skill_route_hook` с
JEV_SKILL_DIRS=~/.hermes/skills. Ключ Jev плагин не держит — его получает только
дочерний процесс (--keyed внутри skill_route). Degraded и любая ошибка — None:
хук молчит и ничего не блокирует.
"""
import json
import os
import subprocess
from pathlib import Path

AGENTS_HOME = Path(__file__).resolve().parents[3]  # <repo>/orchestration/jev/hermes_jev/
DEFAULT_SKILLS = Path.home() / ".hermes" / "skills"
EVENT = "pre_llm_call"
TIMEOUT_S = 30


def _skill_dirs() -> str:
    return os.environ.get("JEV_SKILL_DIRS") or str(DEFAULT_SKILLS)


def _hint(user_message: str) -> str | None:
    payload = json.dumps({"hook_event_name": EVENT,
                          "extra": {"user_message": user_message, "is_first_turn": True}})
    try:
        proc = subprocess.run(
            ["python3", "-m", "orchestration.jev.skill_route_hook"],
            input=payload, capture_output=True, text=True, cwd=str(AGENTS_HOME),
            env={**os.environ, "JEV_SKILL_DIRS": _skill_dirs()}, timeout=TIMEOUT_S)
        data = json.loads(proc.stdout) if proc.returncode == 0 and proc.stdout.strip() else {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    context = data.get("context") if isinstance(data, dict) else None
    return context if isinstance(context, str) and context else None


def _on_pre_llm_call(user_message=None, is_first_turn=False, **_kw):
    if is_first_turn is not True or not isinstance(user_message, str) or not user_message:
        return None
    hint = _hint(user_message)
    return {"context": hint} if hint else None


def register(ctx) -> None:
    ctx.register_hook(EVENT, _on_pre_llm_call)
