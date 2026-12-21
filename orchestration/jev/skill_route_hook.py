"""Хук маршрута скиллов Jev (шаг 4b/J4): выбор скилла, не совет.

Читает JSON со stdin: Claude/Codex/grok — поле prompt; Antigravity (agy) —
HookArgs без текста, последний <USER_REQUEST> из transcriptPath при
invocationNum 0; Hermes — shell-хук pre_llm_call (hook_event_name + extra).
Зовёт CLI skill_route с --keyed-логикой (ключ получает только дочерний процесс
Jev) и решает по топ-1 вероятности (пороги rules.SELECT_THRESHOLD /
HINT_THRESHOLD, замер — fixtures/skill_route): (a) уверен — печатает тело
SKILL.md как «Jev выбрал скилл … — применяй его сейчас:» (Claude Code и Codex
кладут stdout хука в контекст; agy — injectSteps systemMessage; Hermes —
{"context": …}), (b) не уверен — одна строка «Jev советует скилл …»,
(c) ниже — пусто. При degraded/предфильтре и любой ошибке — пусто и rc 0:
хук ничего не добавляет и никогда не блокирует.
"""
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# Дом агентов — три уровня вверх от этого файла (как agentsHome() в pi_jev.ts):
# CLI зовётся подпроцессом с cwd=дом, ключ остаётся вне этого процесса.
AGENTS_HOME = Path(__file__).resolve().parent.parent.parent
TIMEOUT_S = 8
BODY_MAX_CHARS = 12000
# Никогда не грузить телом (a): наблюдатель вызывается своим протоколом,
# а не выбором маршрута; остальное — по флагу frontmatter ниже.
NEVER_SELECT = {"task-observer"}

try:
    from orchestration.jev import rules
    from orchestration.state_paths import project_dir
except ImportError:  # запуск скриптом: пакет ищется от дома агентов
    sys.path.insert(0, str(AGENTS_HOME))
    from orchestration.jev import rules
    from orchestration.state_paths import project_dir


def skill_dirs(project_cwd: str | None) -> str:
    """Одинаковый порядок реестра и чтения тела для всех оболочек и проекта."""
    home = Path.home()
    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    roots = [home / ".claude/skills", codex / "skills",
             home / ".gemini/config/skills", home / ".agents/skills"]
    if project_cwd:
        project = Path(project_cwd)
        roots += [project / ".claude/skills", project / ".codex/skills",
                  project / ".gemini/skills", project / ".gemini/config/skills",
                  project / ".agents/skills"]
    dirs = [directory for root in roots for directory in (root, root / "own", root / "vendor", root / ".system")]
    return os.pathsep.join(str(d) for d in dirs)


def _route_top(prompt: str, project_cwd: str | None = None, *,
               registry: str | None = None) -> list | None:
    """Топ [(имя, p)] маршрута или None (хук молчит)."""
    env = {**os.environ, "JEV_SKILL_DIRS":
           registry or os.environ.get("JEV_SKILL_DIRS") or skill_dirs(project_cwd)}
    proc = subprocess.run(
        [sys.executable, "-m", "orchestration.jev.skill_route",
         "--prompt", prompt, "--json", "--keyed"],
        capture_output=True, text=True, cwd=str(AGENTS_HOME), env=env, timeout=TIMEOUT_S)
    if proc.returncode != 0:
        return None
    try:
        route = json.loads(proc.stdout)
    except ValueError:
        return None
    top = route.get("top") if isinstance(route, dict) else None
    return top or None


def _skill_file(name: str, dirs: str) -> Path | None:
    """Первый <dir>/<name>/SKILL.md из реестра; чужие имена не выходят наружу."""
    safe = name if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) else None
    if safe is None:
        return None
    for raw in dirs.split(":"):
        if not raw:
            continue
        candidate = Path(raw) / safe / "SKILL.md"
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _frontmatter(path: Path) -> tuple[str | None, bool]:
    """(первая строка description, disable-model-invocation) из SKILL.md."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, False
    if not text.startswith("---"):
        return None, False
    disabled = False
    desc = None
    for line in text.splitlines()[1:]:
        if line.strip() == "---":
            break
        if line.startswith("description:"):
            first = line.split(":", 1)[1].strip().strip("\"'").splitlines()
            if first and first[0].strip():
                desc = first[0].strip()
        elif re.match(r"disable-model-invocation:\s*true\s*$", line):
            disabled = True
    return desc, disabled


def _dedup_state_dir() -> Path:
    """Каталог кэша дедупликации (наряд tokens-agents-1010, М3).

    Durable state дома агентов — рядом с skill_selections.jsonl; для тестов
    переопределяется JEV_DEDUP_DIR. Битый/недоступный каталог — прежнее
    поведение (вставить), поэтому никакой инициализации здесь не нужно.
    """
    env = os.environ.get("JEV_DEDUP_DIR")
    if env:
        return Path(env)
    return project_dir(AGENTS_HOME) / "skill_route_dedup"


def _transcript_generation(path: str | None) -> str | None:
    """Поколение контекста: стабильно при обычных добавлениях в транскрипт,
    меняется при сжатии.

    Обычный ход дописывает строки: первая строка и счётчик компакт-саммари
    не меняются — находка остаётся подавленной. Сжатие либо переписывает
    файл (новая первая строка), либо дописывает саммари (счётчик растёт) —
    поколение другое, находка снова видна. Нет пути/файла — None:
    дедупликация отключается (вставить). Если оба маркера промахнулись
    (нестандартное сжатие), худший исход — повторная вставка, не потеря.
    """
    if not path:
        return None
    try:
        with open(path, "rb") as fh:
            first = fh.readline()
            compacts = 0
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                compacts += (chunk.count(b'"isCompactSummary":true')
                             + chunk.count(b'"isCompactSummary": true'))
    except OSError:
        return None
    return f"{hashlib.sha256(first).hexdigest()[:16]}:{compacts}"


def _identity(data: dict) -> dict | None:
    """Ключ дедупликации из payload хука: сессия + agent_id + поколение.

    Нет сессии или поколения — None: тело вставляется как раньше.
    """
    session = data.get("session_id") or data.get("sessionId")
    if not isinstance(session, str) or not session.strip():
        return None
    transcript = data.get("transcriptPath") or data.get("transcript_path") or ""
    return {
        "session": session,
        "agent_id": data.get("agent_id") or data.get("agentId") or "main",
        "generation": _transcript_generation(
            transcript if isinstance(transcript, str) else None),
    }


def delivered_before(body: str, identity: dict | None) -> bool | None:
    """True — тело уже вставляли в этом поколении (подавить вставку);
    False — записали как первое; None — дедупликация недоступна (вставить).

    Схема _fresh_advisories (pre_tool_use_retrieval.py, репозиторий Shopware):
    хэши вместо текста, неблокирующий flock, любой отказ — прежнее поведение.
    Ключ файла — сессия + agent_id + поколение, поэтому чужой дочерний агент
    и находка после сжатия не подавляются. Занятый замок (параллельный вызов)
    тоже вставляет: худший исход — повторная вставка, а не потеря находки.
    Битый JSON кэша — список начинается заново (вставить и перезаписать).
    """
    if not identity:
        return None
    generation = identity.get("generation")
    session = identity.get("session")
    if not session or not generation:
        return None
    agent = identity.get("agent_id") or "main"
    fingerprint = hashlib.sha256(body.encode("utf-8")).hexdigest()
    key = hashlib.sha256(
        f"{session}\0{agent}\0{generation}".encode("utf-8")).hexdigest()
    try:
        state = _dedup_state_dir()
        state.mkdir(parents=True, exist_ok=True)
        fd = os.open(state / f"{key}.json", os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return None
            fh.seek(0)
            raw = fh.read()
            try:
                seen = json.loads(raw) if raw else []
            except ValueError:
                seen = []
            if not isinstance(seen, list):
                seen = []
            if fingerprint in seen:
                return True
            seen.append(fingerprint)
            fh.seek(0)
            json.dump(seen, fh)
            fh.truncate()
            return False
    except (OSError, ValueError):
        return None


def _hint_line(name: str, p: float, path: Path | None) -> str:
    """Исход (b): одна строка-совет с первой строкой описания."""
    desc = None
    if path is not None:
        desc, _disabled = _frontmatter(path)
    return (f"Jev советует скилл {name} (p={p:.2f}): загрузи его инструментом "
            f"Skill, если задача о {desc or name}")


def _select_text(name: str, p: float, path: Path) -> str | None:
    """Исход (a): тело SKILL.md с шапкой; нечитаемое тело — None (фолбэк в (b))."""
    try:
        body = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if len(body) > BODY_MAX_CHARS:
        body = body[:BODY_MAX_CHARS] + f"(обрезано: открой файл {path})"
    return f"Jev выбрал скилл {name} (p={p:.2f}) — применяй его сейчас:\n{body}"


def route_hint(prompt: str, project_cwd: str | None = None, *,
               registry: str | None = None, cli: str | None = None,
               identity: dict | None = None) -> str | None:
    """Текст выбора или None; ошибки — тоже None (хук молчит).

    registry — явный JEV_SKILL_DIRS (Hermes: ~/.hermes/skills, свой реестр).
    Исход (a) здесь же пишется в журнал выборов (см. log_selection).
    identity (сессия + agent_id + поколение) включает дедупликацию исхода (a):
    повтор в том же контексте — None (хук ничего не добавляет), тело не
    заменяется строкой-советом; нет identity — прежнее поведение."""
    top = _route_top(prompt, project_cwd, registry=registry)
    if not top:
        return None
    name, p = str(top[0][0]), float(top[0][1])
    select_at = rules.skill_select_thresholds()[0]
    dirs = registry or os.environ.get("JEV_SKILL_DIRS") or skill_dirs(project_cwd)
    path = _skill_file(name, dirs)
    if p >= select_at:
        _desc, disabled = _frontmatter(path) if path is not None else (None, False)
        if path is not None and name not in NEVER_SELECT and not disabled:
            text = _select_text(name, p, path)
            if text is not None:
                if delivered_before(text, identity) is True:
                    return None
                log_selection(name, p, prompt, cli or _detect_cli({}))
                return text
        return _hint_line(name, p, path)
    # top приходит из route() только после stage 2 (confirm ≥ CONFIRM_THRESHOLD);
    # p — размазанная choice-вероятность, порог совета по ней уже не гейт
    # (review P1: подтверждённый победитель с p ниже 0.35 молча терялся).
    return _hint_line(name, p, path)


def _detect_cli(data: dict) -> str:
    """Откуда вызван хук: agy / hermes / значение JEV_CLI (иначе claude-code)."""
    if os.environ.get("JEV_HOOK_FORMAT") == "antigravity":
        return "agy"
    if isinstance(data, dict) and data.get("hook_event_name") == "pre_llm_call":
        return "hermes"
    return os.environ.get("JEV_CLI", "claude-code")


def log_selection(skill: str, p: float, prompt: str, cli: str) -> None:
    """Один JSON-ряд исхода (a): {ts, cli, skill, p, prompt_sha256}, без текста."""
    try:
        log = project_dir(AGENTS_HOME) / "skill_selections.jsonl"
        row = {"ts": datetime.now(timezone.utc).isoformat(), "cli": cli,
               "skill": skill, "p": round(float(p), 4),
               "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()}
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _pick_prompt(data: dict) -> str | None:
    """Текст задачи из payload хука: Claude/Codex/grok — prompt, Antigravity
    (HookArgs JSON, protojson-имена) — lastUserInput; принимаем оба написания."""
    for key in ("prompt", "lastUserInput", "last_user_input"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return None


USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.DOTALL)


def _prompt_from_transcript(path: str) -> str | None:
    """Antigravity не кладёт текст ввода в HookArgs: последний <USER_REQUEST>
    из transcriptPath (JSONL, тип USER_INPUT) — только у свежей записи."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()[-100:]
    except OSError:
        return None
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") == "USER_INPUT" and isinstance(entry.get("content"), str):
            match = USER_REQUEST_RE.search(entry["content"])
            if match:
                return match.group(1).strip()
    return None


def _first_invocation(data: dict) -> bool:
    """Antigravity зовёт PreInvocation на каждый вызов модели; маршрут — только
    invocationNum 0 (первый вызов каскада, сразу после сообщения пользователя)."""
    num = data.get("invocationNum", data.get("invocation_num", 0))
    return isinstance(num, int) and num == 0


def _project_dir(data: dict) -> str | None:
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else None
    if cwd:
        return cwd
    spaces = data.get("workspacePaths") or data.get("workspace_paths")
    if isinstance(spaces, list) and spaces and isinstance(spaces[0], str):
        return spaces[0]
    return None


def _hermes_prompt(data: dict) -> str | None:
    """Hermes shell-хук (config.yaml hooks.pre_llm_call): stdin JSON с hook_event_name
    и extra{user_message, is_first_turn}; маршрут — только первый ход сессии,
    иначе каждый вызов модели внутри хода звал бы Jev заново."""
    if data.get("hook_event_name") != "pre_llm_call":
        return None
    extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
    if extra.get("is_first_turn") is not True:
        return None
    prompt = extra.get("user_message")
    return prompt if isinstance(prompt, str) and prompt else None


def main() -> int:
    try:
        data = json.load(sys.stdin)
        prompt = _pick_prompt(data) if isinstance(data, dict) else None
        fmt = os.environ.get("JEV_HOOK_FORMAT")
        cli = _detect_cli(data) if isinstance(data, dict) else _detect_cli({})
        if prompt is None and isinstance(data, dict) and _first_invocation(data):
            transcript = data.get("transcriptPath") or data.get("transcript_path") or ""
            prompt = _prompt_from_transcript(transcript)
        if prompt:
            identity = _identity(data) if isinstance(data, dict) else None
            hint = route_hint(prompt, _project_dir(data) or os.getcwd(), cli=cli,
                              identity=identity)
            if hint:
                if fmt == "antigravity":
                    # Antigravity (agy): результат PreInvocation — injectSteps,
                    # шаг systemMessage; JSON-имена camelCase (живая проба 19.09:
                    # snake_case молча отбрасывается), вложенность двойная —
                    # шаг.system_message → HookSystemMessage.system_message.
                    print(json.dumps(
                        {"injectSteps": [{"systemMessage": {"systemMessage": hint}}]},
                        ensure_ascii=False))
                else:
                    print(hint)
            return 0
        if isinstance(data, dict):
            hermes_prompt = _hermes_prompt(data)
            if hermes_prompt:
                cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else None
                hint = route_hint(
                    hermes_prompt, cwd, cli=cli,
                    registry=str(Path.home() / ".hermes" / "skills"))
                if hint:
                    print(json.dumps({"context": hint}, ensure_ascii=False))
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
