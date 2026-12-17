#!/usr/bin/env python3
"""PreToolUse(Agent): дорогая модель субагента — только по допуску.

Решение владельца 10.10 (волна tokens-*-1010): субагенты по умолчанию haiku.
Хук — защита, не гарантия: любой запуск субагента с эффективной моделью
opus/fable без допуска отклоняется. Прежние исключения cat-skeptic и
code-coroner сняты 07.12.2026: агенты выведены из канона (TruthSource, архив).

Как разбирается модель (Astra, раздел 2):
  - явная model в tool_input: алиасы и полные ID вида claude-opus-* —
    дорогая, если в имени есть opus или fable (подстрока, без реестра версий);
  - inherit — модель родителя: CLAUDE_MODEL/ANTHROPIC_MODEL из окружения,
    иначе ключ model из ~/.claude/settings.json; родитель opus/fable —
    отказ для субагента;
  - модель не указана — frontmatter агента: <cwd>/.claude/agents/<тип>.md,
    ~/.claude/agents/<тип>.md, плагинные агенты (~/.claude/plugins/**/agents);
  - нет определения — встроенные: general-purpose (CLAUDE_CODE_SUBAGENT_MODEL,
    без неё — запасное значение кода sonnet), Explore и Plan (haiku, решение владельца 10.10);
  - неизвестный агент — отказ: неизвестное определение не может молча
    авторизовать дорогую работу;
  - resume/follow-up: тип известен — как обычный запуск; тип неизвестен —
    модель из транскрипта субагента subagents/agent-<id>.jsonl, иначе отказ.

Допуск. Внешний файл вне доступной агенту на запись конфигурации:
$HW_MODEL_GRANTS_DIR или ~/.local/state/hollywool-agents/model-grants/,
файлы 0600, пишет только orchestration/model_grant.py (HMAC-подпись ключом
в том же каталоге). Поля: task, model, agent, issued, expires, sig. Расходуется
атомарно (flock + os.replace в consumed/), ровно один раз, аудит-строка в
grants.log. Простой переменной окружения разрешения нет.

Ошибки хука не валяют сессию: неразобранный вход — прежнее поведение (пусто).
Зарегистрировать в ~/.claude/settings.json после слияния — фрагмент в описании
PR; живые ~/.claude хук не трогает.
"""

import fcntl
import hashlib
import hmac
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

# Дорогие модели: подстрока в нормализованном имени (алиас opus, полный
# claude-opus-4-5, fable, opusplan). Подстрока, а не точное имя: новые версии
# не должны молча обходить гейт.
EXPENSIVE_MARKS = ("opus", "fable")

BUILTIN_MODELS = {"explore": "haiku", "plan": "haiku"}
DEFAULT_SUBAGENT_MODEL = "sonnet"

GRANT_REQUIRED_FIELDS = ("task", "model", "expires", "sig")


def grants_dir() -> Path:
    env = os.environ.get("HW_MODEL_GRANTS_DIR")
    if env:
        return Path(env)
    return Path.home() / ".local" / "state" / "hollywool-agents" / "model-grants"


def is_expensive(model: str | None) -> bool:
    if not isinstance(model, str):
        return False
    low = model.lower()
    return any(mark in low for mark in EXPENSIVE_MARKS)


def parent_model() -> str | None:
    """Модель родителя: окружение лаунчера, затем ключ model настроек."""
    for key in ("CLAUDE_MODEL", "ANTHROPIC_MODEL"):
        value = os.environ.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    try:
        settings = json.loads(
            (Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = settings.get("model")
    return value if isinstance(value, str) and value.strip() else None


def requested_model(tool_input: dict) -> str | None:
    """Явная model из tool_input (aliase и полные ID приходят строкой)."""
    value = tool_input.get("model")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def agent_type_of(tool_input: dict) -> str | None:
    for key in ("subagent_type", "subagentType", "agent_type", "agentType", "name"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def frontmatter_model(path: Path) -> str | None:
    """model из frontmatter агента (model: / model: inherit); нет — None."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not text.startswith("---"):
        return None
    for line in text.splitlines()[1:]:
        if line.strip() == "---":
            break
        match = re.match(r"model:\s*(.+?)\s*$", line)
        if match:
            # YAML-кавычки — синтаксис, не часть значения: "inherit" это inherit.
            value = match.group(1)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value.strip()
    return None


def agent_dirs(cwd: str | None) -> list[Path]:
    """Каталоги определений агентов: проект, дом, плагины. HW_AGENTS_DIRS —
    только для тестов (подложные деревья без живого ~/.claude)."""
    env = os.environ.get("HW_AGENTS_DIRS")
    if env:
        return [Path(p) for p in env.split(":") if p]
    dirs = []
    if cwd:
        dirs.append(Path(cwd) / ".claude" / "agents")
    home = Path.home() / ".claude"
    dirs.append(home / "agents")
    # Шаблон целиком в аргументе glob: подстановки разворачиваются от корня
    # плагинов, в dirs попадают сами каталоги agents/ с определениями.
    for pattern in ("plugins/*/agents", "plugins/cache/*/*/agents"):
        try:
            dirs.extend(p for p in home.glob(pattern) if p.is_dir())
        except OSError:
            continue
    return dirs


def resume_model(tool_input: dict, transcript_path: str | None) -> str | None:
    """Follow-up без типа: модель из транскрипта субагента (последняя
    assistant-запись несёт model). Не нашли — None (неизвестно, отказ)."""
    resume = tool_input.get("resume")
    if not (isinstance(resume, str) and resume.strip()):
        return None
    if not transcript_path:
        return None
    candidate = Path(transcript_path).parent / "subagents" / f"agent-{resume}.jsonl"
    try:
        with candidate.open(encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()[-50:]
    except OSError:
        return None
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = entry.get("message") or {}
        model = message.get("model") if isinstance(message, dict) else None
        if isinstance(model, str) and model.strip():
            return model.strip()
    return None


def effective_model(tool_input: dict, payload: dict) -> tuple[str | None, str | None]:
    """(модель или None, тип или None); None-модель при известном типе
    значит «резолв не удался» — отказ. Логика описана в шапке."""
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    transcript = payload.get("transcript_path") or payload.get("transcriptPath")
    if not isinstance(transcript, str):
        transcript = None
    explicit = requested_model(tool_input)
    agent_type = agent_type_of(tool_input)
    if explicit:
        if explicit.lower() == "inherit":
            # Родитель без маркера — умолчание CLI (sonnet), не «неизвестно»:
            # неизвестен может быть только субагент, не родитель.
            return parent_model() or DEFAULT_SUBAGENT_MODEL, agent_type
        return explicit, agent_type
    if agent_type is None:
        return resume_model(tool_input, transcript), None
    low = agent_type.lower()
    for directory in agent_dirs(cwd):
        model = frontmatter_model(directory / f"{agent_type}.md")
        if model is None:
            continue
        if model.lower() == "inherit":
            return parent_model(), agent_type
        return model, agent_type
    if low in BUILTIN_MODELS:
        return BUILTIN_MODELS[low], agent_type
    if low == "general-purpose":
        return os.environ.get("CLAUDE_CODE_SUBAGENT_MODEL") or DEFAULT_SUBAGENT_MODEL, agent_type
    return None, agent_type  # неизвестный агент


def grant_signature(body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False)
    key = (grants_dir() / ".key").read_bytes().strip()
    return hmac.new(key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def grant_valid(grant: dict, family: str, agent_type: str | None = None) -> bool:
    """Подпись, поля, срок и скоуп; модель допуска — та же семья (opus-допуск
    закрывает claude-opus-* и наоборот)."""
    if not isinstance(grant, dict) or any(f not in grant for f in GRANT_REQUIRED_FIELDS):
        return False
    try:
        sig = dict(grant)
        expected = sig.pop("sig")
        if not hmac.compare_digest(grant_signature(sig), str(expected)):
            return False
        expires = datetime.fromisoformat(str(grant["expires"]))
    except (OSError, ValueError, TypeError):
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires <= datetime.now(timezone.utc):
        return False
    if not is_expensive(str(grant.get("model"))):
        return False
    # Скоуп: выданный агенту допуск тратит только он; пусто/нет — любой.
    grant_agent = grant.get("agent")
    if isinstance(grant_agent, str) and grant_agent.strip() and \
            grant_agent.strip() != (agent_type or "").strip():
        return False
    # Семья допуска обязана совпадать с запрошенной: opus-допуск закрывает
    # claude-opus-* и алиас opus, fable-допуск — только fable.
    return family in str(grant["model"]).lower()


def consume_grant(family: str, agent_type: str | None) -> str | None:
    """Первый валидный допуск семьи расходуется атомарно; путь — аудит."""
    directory = grants_dir()
    consumed = directory / "consumed"
    try:
        consumed.mkdir(parents=True, exist_ok=True)
        names = sorted(p for p in directory.glob("*.json") if p.is_file())
    except OSError:
        return None
    for path in names:
        try:
            grant = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not grant_valid(grant, family, agent_type):
            continue
        lock = directory / ".consume.lock"
        try:
            with lock.open("a", encoding="utf-8") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX)
                try:
                    if not path.exists():
                        continue  # уже потрачен параллельным вызовом
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                    path.replace(consumed / f"{path.stem}.{stamp}.json")
                finally:
                    fcntl.flock(guard, fcntl.LOCK_UN)
            audit(consumed, path.name, grant, agent_type)
            return path.name
        except OSError:
            continue
    return None


def audit(consumed: Path, name: str, grant: dict, agent_type: str | None) -> None:
    """Аудит-строка расхода допуска; сбой журнала расход не отменяет."""
    try:
        row = (f"{datetime.now(timezone.utc).isoformat()} GRANT_USED grant={name} "
               f"task={grant.get('task')} model={grant.get('model')} "
               f"agent={agent_type or grant.get('agent')}\n")
        with (consumed.parent / "grants.log").open("a", encoding="utf-8") as fh:
            fh.write(row)
    except OSError:
        pass


def deny_json(reason: str) -> str:
    return json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }, ensure_ascii=False)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0  # мусорный вход не валяет сессию
    if not isinstance(payload, dict):
        return 0
    if str(payload.get("hook_event_name") or "") != "PreToolUse":
        return 0
    tool = str(payload.get("tool_name") or payload.get("toolName") or "")
    if tool.rsplit(".", 1)[-1].lower() not in {"agent", "task"}:
        return 0
    tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
    if not isinstance(tool_input, dict):
        return 0
    model, agent_type = effective_model(tool_input, payload)
    if model is None:
        print(deny_json(
            f"Неизвестный субагент «{agent_type or tool_input.get('resume') or '—'}»: "
            "определение не найдено, модель не разобрать. Неизвестное определение "
            "не может молча авторизовать дорогую работу: укажи subagent_type "
            "определённого агента (general-purpose/Explore/Plan или frontmatter "
            "в .claude/agents)."))
        return 0
    if not is_expensive(model):
        return 0
    family = "fable" if (model and "fable" in model.lower()) else "opus"
    if consume_grant(family, agent_type):
        return 0  # валидный допуск потрачен — ровно один раз
    print(deny_json(
        f"Дорогая модель субагента отклонена: {model} (агент {agent_type or '—'}). "
        "Субагентам — haiku/sonnet; opus/fable только по допуску: файл в "
        "~/.local/state/hollywool-agents/model-grants/ выдаёт "
        "orchestration/model_grant.py issue (владелец/координатор). "
        "Простая переменная окружения разрешением не считается."))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
