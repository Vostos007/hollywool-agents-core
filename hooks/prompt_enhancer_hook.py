#!/usr/bin/env python3
"""Кросс-оболочечный хук Prompt Enhancer («++») для Codex и Antigravity (AGY).

Срабатывает, когда в сообщении пользователя есть триггер `++` в любой части
промпта (в начале, середине, конце; слитно со словами или через пробел), кроме
защищённых фрагментов (блоки кода, inline code, URL, `+++` в diff, C++/g++).

- Codex (`UserPromptSubmit`): читает `prompt` из stdin JSON, печатает усиленную
  постановку задачи в stdout (Codex добавляет stdout в контекст хода).
- AGY (`PreInvocation`, `HW_HOOK_FORMAT=antigravity`): улучшает запрос в начале
  хода (`invocationNum == 0`) и сообщение, присланное человеком посреди хода
  (новый `USER_INPUT` в `transcriptPath` при `invocationNum > 0`); повтор уже
  улучшенного в этом разговоре текста молчит (список обработанных ключей,
  последние 64, в `<artifactDirectoryPath>/scratch/`
  `.prompt_enhancer_state.json`, ключ `conversationId`). Читает последний
  `<USER_REQUEST>` из `transcriptPath` и возвращает
  `{"injectSteps": [{"systemMessage": {"systemMessage": ...}}]}`.

Внутри заданий `hw-run` (`HW_RUN_JOB_ID`) и дочерних вызовов
(`PROMPT_ENHANCER_CHILD=1`) молчит. Любой сбой или таймаут — тихий выход 0:
отправка сообщения никогда не блокируется.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections import deque
from pathlib import Path

AGENTS_HOME = Path(__file__).resolve().parent.parent
TIMEOUT_S = 18
TASK_MAX_CHARS = 6000
DRAFT_MAX_CHARS = 8000

STATE_MAX_KEYS = 64
MANUAL_MARKER = "++"
_INLINE_OR_PLUS = re.compile(
    r"(?<!`)(`+)(?!`)(?:(?!\r?\n(?:[ \t]*>)*[ \t]*\r?\n)[\s\S])*?(?<!`)\1(?!`)|<https?://[^\s<>]+>|https?://[^\s<>]+|\+{2,}",
    re.IGNORECASE,
)
_CPP_NAME = re.compile(r"(?:^|[^\w])(?:c|g|clang|libstdc)$", re.IGNORECASE | re.UNICODE)
_WORD_CHAR = re.compile(r"[^\W]", re.UNICODE)
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.DOTALL)
_TASK_TAG_RE = re.compile(r"<task>\s*([\s\S]*?)\s*</task>", re.IGNORECASE)
_FACT_RE = re.compile(
    r"(?:#\d+\b|\b[0-9a-f]{7,40}\b|(?:~|/|\./)?[\w.-]+(?:/[\w.-]+)+(?:\.[A-Za-z0-9]+)?)"
)

SYSTEM_PROMPT = (
    "Rewrite the person's draft as a clear, concise final task for a coding orchestrator agent. "
    "Keep the person's intent and EVERY fact (file paths, PR numbers, SHAs, commands, constraints) verbatim. "
    "First line: 'Цель: ...'. Write in the language of the draft (imperative). "
    "Do not ask questions; if a minor detail is missing, state one line 'Допущение: ...'. "
    "For non-trivial tasks include concrete done criteria. "
    "Return ONLY the task inside <task>...</task> with no text outside the tags."
)


def _is_word_char(ch: str) -> bool:
    return bool(ch) and bool(_WORD_CHAR.match(ch))


def _expand_tabs(line: str) -> str:
    if "\t" not in line:
        return line
    col = 0
    out: list[str] = []
    for ch in line:
        if ch == "\t":
            n = 4 - (col % 4)
            out.append(" " * n)
            col += n
        else:
            out.append(ch)
            col += 1
    return "".join(out)


def _strip_quote_prefix_exact(vis: str, depth: int) -> str | None:
    rest = vis
    for _ in range(depth):
        m = re.match(r"^ {0,3}> ?", rest)
        if not m:
            return None
        rest = rest[m.end():]
    return rest


def _strip_all_quotes(vis: str) -> tuple[int, str]:
    depth = 0
    rest = vis
    while True:
        m = re.match(r"^ {0,3}> ?", rest)
        if not m:
            break
        depth += 1
        rest = rest[m.end():]
    return depth, rest


def _split_fenced_segments(src: str) -> list[tuple[str, bool]]:
    """Делит текст на обычные и fenced-code сегменты (CRLF, 4-col табы, цитаты `>`, списки, CommonMark)."""
    lines = src.split("\n")
    segments: list[tuple[str, bool]] = []
    buf: list[str] = []
    fence_char = ""
    fence_len = 0
    fence_quote_depth = 0
    fence_indent = 0
    list_quote_depth = 0
    list_indent = 0
    in_paragraph = False
    i = 0
    while i < len(lines):
        raw_line = lines[i]
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        vis = _expand_tabs(line)
        if not fence_char:
            depth, rest = _strip_all_quotes(vis)
            is_blank = not rest.strip(" ")
            if is_blank:
                in_paragraph = False
            if list_indent > 0 and (
                depth < list_quote_depth
                or (not is_blank and (len(rest) - len(rest.lstrip(" "))) < list_indent)
            ):
                list_indent = 0
                list_quote_depth = 0
            container_indent = list_indent if depth == list_quote_depth else 0
            inner = rest[container_indent:] if (container_indent > 0 and not is_blank) else rest
            is_thematic = bool(re.match(r"^ {0,3}(?:(-)(?: *-){2,}|(\*)(?: *\*){2,}|(_)(?: *_){2,}) *$", inner))
            if is_thematic:
                in_paragraph = False
                list_match = None
            else:
                list_match = re.match(r"^( {0,3}(?:([-*+])|(\d{1,9})[.)]) +)(.*)$", inner)
            if list_match:
                ordered_num = list_match.group(3)
                can_interrupt = (ordered_num is None) or (ordered_num == "1") or (not in_paragraph)
                if can_interrupt:
                    container_indent += len(list_match.group(1))
                    list_indent = container_indent
                    list_quote_depth = depth
                    inner = list_match.group(4)
                    in_paragraph = False
            open_match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", inner)
            if open_match and not (open_match.group(1)[0] == "`" and "`" in open_match.group(2)):
                if buf:
                    segments.append(("\n".join(buf) + "\n", False))
                buf = [raw_line]
                fence_quote_depth = depth
                fence_indent = container_indent
                fence_char = open_match.group(1)[0]
                fence_len = len(open_match.group(1))
                in_paragraph = False
                i += 1
                continue
            buf.append(raw_line)
            if not is_blank:
                in_paragraph = not bool(re.match(r"^ {0,3}(?:#{1,6}(?: |$)|(?:(-)(?: *-){2,}|(\*)(?: *\*){2,}|(_)(?: *_){2,}) *$)", inner))
        else:
            stripped = _strip_quote_prefix_exact(vis, fence_quote_depth) if fence_quote_depth > 0 else vis
            is_blank = stripped is not None and not stripped.strip(" ")
            if stripped is None:
                inner = None
            elif fence_indent > 0 and not is_blank:
                lead = len(stripped) - len(stripped.lstrip(" "))
                inner = stripped[fence_indent:] if lead >= fence_indent else None
            elif fence_indent > 0:
                inner = stripped[min(fence_indent, len(stripped)):]
            else:
                inner = stripped
            if inner is None:
                segments.append(("\n".join(buf) + "\n", True))
                buf = []
                fence_char = ""
                fence_len = 0
                fence_quote_depth = 0
                fence_indent = 0
                list_indent = 0
                list_quote_depth = 0
                in_paragraph = False
                continue  # re-process current line outside the closed blockquote/list fence
            buf.append(raw_line)
            if re.match(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}} *$", inner):
                suffix = "\n" if i < len(lines) - 1 else ""
                segments.append(("\n".join(buf) + suffix, True))
                buf = []
                fence_char = ""
                fence_len = 0
                fence_quote_depth = 0
                fence_indent = 0
                in_paragraph = False
        i += 1
    if buf:
        segments.append(("\n".join(buf), bool(fence_char)))
    return segments


def manual_request(text: str) -> str | None:
    """Извлекает черновик, если в тексте есть триггер `++` в любой позиции.

    Защищённые участки (fenced code blocks, inline code, URL), 3+ плюсов (`+++`)
    и названия компиляторов/языка (`C++`, `C++17`, `g++`, `clang++`, `libstdc++6`)
    не считаются триггером. Если после удаления триггеров текста не осталось — None.
    """
    src = str(text or "")
    found = False
    parts: list[str] = []
    for seg_text, is_code in _split_fenced_segments(src):
        if is_code:
            parts.append(seg_text)
            continue
        last = 0
        for match in _INLINE_OR_PLUS.finditer(seg_text):
            token = match.group(0)
            idx = match.start()
            if token != MANUAL_MARKER:
                continue
            before = seg_text[:idx]
            next_ch = seg_text[idx + len(MANUAL_MARKER):idx + len(MANUAL_MARKER) + 1]
            if _CPP_NAME.search(before) and not (next_ch and (next_ch.isalpha() or next_ch == "_")):
                continue
            found = True
            prev_ch = seg_text[idx - 1] if idx > 0 else ""
            between_words = _is_word_char(prev_ch) and _is_word_char(next_ch)
            chunk = seg_text[last:idx]
            if between_words:
                parts.append(chunk)
                parts.append(" ")
            else:
                if chunk.endswith(" ") and next_ch == " ":
                    chunk = chunk[:-1]
                elif not chunk and parts and parts[-1].endswith(" ") and next_ch == " ":
                    parts[-1] = parts[-1][:-1]
                parts.append(chunk)
            last = idx + len(MANUAL_MARKER)
        parts.append(seg_text[last:])
    if not found:
        return None
    rest = "".join(parts).strip()
    return rest if rest else None


def extract_facts(draft: str) -> list[str]:
    """Короткий список проверяемых фактов черновика (PR, SHA, пути файлов)."""
    seen: list[str] = []
    for match in _FACT_RE.finditer(draft):
        val = match.group(0)
        if val not in seen:
            seen.append(val)
    return seen[:20]


def parse_enhanced(raw: str, draft: str) -> str | None:
    """Достаёт <task>...</task> из ответа модели и дописывает потерянные факты."""
    lines = [
        line for line in str(raw or "").splitlines()
        if not line.startswith("[jev-pi-off]")
    ]
    cleaned = "\n".join(lines).strip()
    if not cleaned:
        return None
    tag = _TASK_TAG_RE.search(cleaned)
    task = (tag.group(1) if tag else cleaned).strip()
    if not task:
        return None
    missing = [fact for fact in extract_facts(draft) if fact not in task]
    if missing:
        task = f"{task}\n\nФакты черновика: {', '.join(missing)}"
    return task[:TASK_MAX_CHARS]


def resolve_pi_route(agents_home: Path = AGENTS_HOME) -> tuple[str | None, str] | None:
    """Берёт быстрый дешёвый маршрут pi из roster.yaml + model_registry (без хардкода)."""
    try:
        if str(agents_home) not in sys.path:
            sys.path.insert(0, str(agents_home))
        from orchestration import model_registry  # type: ignore

        roster_path = agents_home / "roster.yaml"
        provider: str | None = None
        if roster_path.is_file():
            text = roster_path.read_text(encoding="utf-8", errors="replace")
            m = re.search(
                r"id:\s*glm-pi\b[\s\S]*?--provider\s+([A-Za-z0-9_.-]+)",
                text,
            )
            if m:
                provider = m.group(1)
        block = model_registry.family_block({"family": "glm", "cli": "pi"})
        model_id = block.get("default_model")
        if isinstance(model_id, str) and model_id.strip():
            return provider, model_id.strip()
    except Exception:
        return None
    return None


def _run_pi_enhancer(draft: str, cwd: str | None, timeout_s: int = TIMEOUT_S) -> str | None:
    route = resolve_pi_route()
    if not route:
        return None
    provider, model_id = route
    cmd = [
        "pi", "--print", "--no-session", "--no-tools", "--thinking", "low",
        "--model", model_id,
        "--system-prompt", SYSTEM_PROMPT,
    ]
    if provider:
        cmd.extend(["--provider", provider])
    facts = extract_facts(draft)
    user_msg = f"Черновик пользователя:\n{draft[:DRAFT_MAX_CHARS]}"
    if facts:
        user_msg += f"\n\nФакты черновика (сохранить дословно): {', '.join(facts)}"
    cmd.append(user_msg)
    env = {**os.environ, "PROMPT_ENHANCER_CHILD": "1", "JEV_PI": "off"}
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=cwd if (cwd and os.path.isdir(cwd)) else None,
            env=env,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return parse_enhanced(proc.stdout, draft)


def _pick_prompt(data: dict) -> str | None:
    for key in ("prompt", "lastUserInput", "last_user_input"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _prompt_from_transcript(path: str) -> str | None:
    """Последний `USER_INPUT` из хвоста транскрипта: текст запроса."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            tail = deque(fh, maxlen=100)
    except OSError:
        return None
    for line in reversed(tail):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "USER_INPUT" and isinstance(entry.get("content"), str):
            match = _USER_REQUEST_RE.search(entry["content"])
            if match:
                return match.group(1).strip()
    return None


def _first_invocation(data: dict) -> bool:
    num = data.get("invocationNum", data.get("invocation_num", 0))
    return isinstance(num, int) and num == 0


def _step_key(prompt: str) -> str:
    """Идентификатор шага: sha256 текста запроса — один и тот же из транскрипта и `lastUserInput`.

    strip() выравнивает транскриптное извлечение (`\n?…\n?` между тегами) с сырым
    `lastUserInput`, чтобы один запрос не получал разные ключи.
    """
    return "sha:" + hashlib.sha256(prompt.strip().encode("utf-8")).hexdigest()


def _state_target(data: dict) -> tuple[Path | None, str | None]:
    """(файл состояния, conversationId) или (None, None), если трекинг недоступен."""
    artifacts = data.get("artifactDirectoryPath") or data.get("artifact_directory_path") or ""
    conv = data.get("conversationId") or data.get("conversation_id") or ""
    if not isinstance(artifacts, str) or not artifacts or not isinstance(conv, str) or not conv:
        return None, None
    return Path(artifacts) / "scratch" / ".prompt_enhancer_state.json", conv


def _read_state(path: Path) -> dict | None:
    """None — файл состояния повреждён или нечитаем: молчать, ничего не улучшать."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):  # ValueError: битые байты UTF-8 (UnicodeDecodeError)
        return None
    try:
        parsed = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _conv_keys(state: dict, conv: str) -> list[str]:
    """Обработанные ключи разговора; старый формат (одна строка) — список из одного ключа."""
    value = state.get(conv)
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [k for k in value if isinstance(k, str)]
    return []


def _write_state(path: Path, conv: str, key: str, state: dict) -> None:
    """Атомарная запись состояния (tmp + os.replace), файл 0o600 через os.open.

    Каталог — только mkdir(mode=0o700): chmod по symlink сменил бы права цели.
    Список ключей разговора обрезается до последних STATE_MAX_KEYS.
    """
    keys = [k for k in _conv_keys(state, conv) if k != key]
    keys.append(key)
    state[conv] = keys[-STATE_MAX_KEYS:]
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _agy_step_allowed(data: dict, first: bool, prompt: str) -> bool:
    """Пускает шаг, чей ключ ещё не обработан в разговоре; повтор — молчит.

    Нет artifactDirectoryPath/conversationId — прежнее поведение: только
    `invocationNum == 0`. Любая ошибка состояния — тихий отказ (отправка
    никогда не блокируется, хук возвращает 0).
    """
    state_path, conv = _state_target(data)
    if state_path is None or conv is None:
        return first
    state = _read_state(state_path)
    if state is None:
        return False
    key = _step_key(prompt)
    if not first and key in _conv_keys(state, conv):
        return False
    try:
        _write_state(state_path, conv, key, state)
    except OSError:
        return False
    return True


def format_hook_output(task: str, fmt: str | None) -> str:
    block = (
        "Prompt Enhancer (++): Улучшенная постановка задачи по черновику пользователя "
        "(приоритет фактам черновика):\n\n"
        f"{task}"
    )
    if fmt == "antigravity":
        # Orca не рисует системные injectSteps-шаги: просим модель показать постановку
        # в собственном ответе; для Codex/Claude вывод не меняется ни на байт.
        block += (
            "\n\nПоказ пользователю: окно чата не показывает это системное сообщение. "
            "Прежде чем вызывать инструменты, начни ответ пользователю строкой «✨ enhancer:», "
            "затем кратко, до 6 строк, перескажи эту постановку: цель, ключевые факты, "
            "ограничения. Сделай это один раз в ответ на эту вставку. "
            "Если пользователь или постановка требуют строгого формата ответа "
            "(только JSON, только число, заданная первая строка и т. п.), "
            "строку «✨ enhancer:» и пересказ не пиши: формат пользователя важнее."
        )
        return json.dumps(
            {"injectSteps": [{"systemMessage": {"systemMessage": block}}]},
            ensure_ascii=False,
        )
    return block


def main() -> int:
    if os.environ.get("PROMPT_ENHANCER_CHILD") == "1" or os.environ.get("HW_RUN_JOB_ID"):
        return 0
    fmt = os.environ.get("HW_HOOK_FORMAT")
    try:
        data = json.load(sys.stdin)
    except (ValueError, OSError):
        return 0
    if not isinstance(data, dict):
        return 0

    first = _first_invocation(data)
    prompt: str | None = None
    if fmt == "antigravity" and not first:
        # посреди хода транскрипт первым: в нём сообщение, присланное посреди хода
        # (`lastUserInput` может остаться запросом начала хода); в начале хода —
        # прежний приоритет: свежий `lastUserInput`, транскрипт только запасной
        transcript = data.get("transcriptPath") or data.get("transcript_path") or ""
        prompt = _prompt_from_transcript(transcript)
    if prompt is None:
        prompt = _pick_prompt(data)
    if prompt is None and fmt == "antigravity":
        transcript = data.get("transcriptPath") or data.get("transcript_path") or ""
        prompt = _prompt_from_transcript(transcript)
    if not prompt:
        return 0

    draft = manual_request(prompt)
    if not draft:
        return 0

    if fmt == "antigravity" and not _agy_step_allowed(data, first, prompt):
        return 0

    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else None
    if not cwd:
        spaces = data.get("workspacePaths") or data.get("workspace_paths")
        if isinstance(spaces, list) and spaces and isinstance(spaces[0], str):
            cwd = spaces[0]

    enhanced = _run_pi_enhancer(draft, cwd)
    if not enhanced:
        return 0
    print(format_hook_output(enhanced, fmt))
    return 0


def _safe_main() -> int:
    """Любой непредвиденный сбой — тихий выход 0: отправка не блокируется."""
    try:
        return main()
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(_safe_main())
