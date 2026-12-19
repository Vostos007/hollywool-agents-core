#!/usr/bin/env python3
"""PreCompact + PostToolUse: сначала раздать шаги исполнителям, потом сжиматься.

Зачем. Автосжатие контекста у оркестратора иногда срабатывает до того, как он
раздал поставленную работу исполнителям; сводка теряет детали задачи. Хук
откладывает АВТОсжатие (trigger=auto), пока в текущем ходе есть поставленная,
но не розданная работа, и разрешает его, когда исполнители уже работают.
Порог autoCompactWindow не меняется; ручное сжатие (trigger=manual) и
субагенты не трогаются.

PreCompact. По хвосту транскрипта (до 8 МБ с конца) ищется текущий ход:
последнее настоящее сообщение человека (не tool_result и не
<task-notification>; запись без текста, но с нетекстовым блоком —
изображение, документ — тоже человек); если после compact_boundary человека нет — ход
считается от границы. «Идут исполнители» — запущенный в фоне Agent, о
завершении которого уведомления ещё не было, — сжатие разрешается. «Раздача
в этом ходе» — Agent/SendMessage/Workflow или Bash с hw-run task после записи
человека — разрешается и сбрасывает цикл. Иначе работа не роздана: до трёх
отсрочек за цикл, дальше сжатие разрешается; также разрешается сразу, когда
контекст уже полон (сумма usage последнего assistant-сообщения достигла
потолка autoCompactWindow + 200000, но не больше 850000) или usage найти
не удалось.

PostToolUse. После раздачи сбрасывает цикл; если предыдущее сжатие было
отложено, один раз напоминает модели через additionalContext.

Состояние — $HW_COMPACT_STATE_DIR или ~/.local/state/hollywool-agents/compact/
<session>.json: session санируется до [A-Za-z0-9_-]; каталог состояния
открывается через O_DIRECTORY|O_NOFOLLOW и проверяется (настоящий каталог, не
симлинк; свой uid; без записи для группы и прочих — как каталог замка в
hw-run), все операции с замком/файлом/tmp идут относительно его дескриптора
(dir_fd), каталог 0700, файл 0600, O_NOFOLLOW, read-modify-write под flock,
запись атомарно (tmp + os.replace). Чужой или подозрительный каталог, а также
существующий, но нечитаемый или неразбираемый файл состояния — состояние не
трогается и не переписывается. Fail-open: любой сбой хука — пустой вывод,
rc 0, сжатие никогда не блокируется из-за собственной ошибки. Содержимое
транскрипта наружу не выходит: в stdout только фиксированные строки.
"""

import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

# Хвост транскрипта, который читаем (первая обрезанная строка отбрасывается).
TAIL_BYTES = 8 * 1024 * 1024

# Столько сжатий откладывается за один цикл, дальше — разрешается.
MAX_DEFERRALS = 3

# Потолок заполненности: autoCompactWindow + 200000, но не больше 850000.
DEFAULT_WINDOW = 400_000
CEILING_MARGIN = 200_000
CEILING_MAX = 850_000

# Инструменты раздачи работы; Bash считается по подстроке hw-run task.
DISPATCH_TOOLS = frozenset({"agent", "sendmessage", "workflow"})
HW_RUN_MARK = "hw-run task"

# Фиксированные строки вывода: содержимое транскрипта сюда не попадает.
BLOCK_JSON = json.dumps({"decision": "block",
                         "reason": "сначала раздай шаги исполнителям, потом сжатие"},
                        ensure_ascii=False)
REMINDER = ("Сжатие отложено: сначала раздай шаги исполнителям (Agent / hw-run), "
            "потом сжатие пройдёт само.")
USAGE_FIELDS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def agent_id_of(payload: dict) -> str | None:
    """agent_id субагента из входа хука; None — вызов основной сессии.

    Та же обёртка, что в coordinator_budget: поле приходит верхнеуровнево
    (agent_id/agentId), в tool_input или вложенным объектом с id.
    """
    for key in ("agent_id", "agentId"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    for holder in (payload, payload.get("tool_input")):
        if not isinstance(holder, dict):
            continue
        for key in ("agent", "subagent"):
            value = holder.get(key)
            if isinstance(value, str) and value:
                return value
            if isinstance(value, dict) and isinstance(value.get("id"), str) and value["id"]:
                return value["id"]
    return None


def state_path(session) -> Path | None:
    """Файл состояния сессии; session санируется, пустое имя — состояния нет."""
    if not isinstance(session, str) or not session:
        return None
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", session)
    if not cleaned:
        return None
    env = os.environ.get("HW_COMPACT_STATE_DIR")
    base = Path(env) if env else Path.home() / ".local" / "state" / "hollywool-agents" / "compact"
    return base / f"{cleaned}.json"


def open_state_dir(directory: Path) -> int | None:
    """fd проверенного каталога состояния: настоящий (не симлинк), свой, без
    записи для группы и прочих — тот же приём, что каталог замка в hw-run.
    Отсутствующий каталог создаётся приватным. None — каталог чужой или
    подозрительный: состояние не трогать (fail-open)."""
    try:
        if not directory.exists() and not directory.is_symlink():
            directory.mkdir(parents=True)
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                     | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022):
        os.close(fd)
        return None
    return fd


def read_state(name: str, dir_fd: int) -> dict | None:
    """Состояние из файла в каталоге dir_fd: {} — файла нет (новая сессия);
    None — файл есть, но не читается или не разбирается: не переписывать и не
    блокировать (fail-open)."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
        try:
            raw = os.read(fd, 1 << 20)
        finally:
            os.close(fd)
        parsed = json.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def update_state(path: Path, mutate):
    """Read-modify-write под flock; mutate правит состояние in place и
    возвращает его для записи или None, если писать не нужно.
    Возвращает состояние; None — каталог или файл состояния недоступны
    (вызывающий разрешает сжатие, состояние не переписывается)."""
    dir_fd = open_state_dir(path.parent)
    if dir_fd is None:
        return None
    try:
        lock_fd = os.open(f"{path.name}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                          0o600, dir_fd=dir_fd)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            state = read_state(path.name, dir_fd)
            if state is None:
                return None
            if mutate(state) is not None:
                data = json.dumps(state, ensure_ascii=False).encode("utf-8")
                tmp = f"{path.name}.{os.getpid()}.tmp"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=dir_fd)
                try:
                    written = 0
                    while written < len(data):
                        written += os.write(fd, data[written:])
                finally:
                    os.close(fd)
                os.replace(tmp, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            return state
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
    except OSError:
        return None
    finally:
        os.close(dir_fd)


def read_tail_records(path: Path) -> list[dict]:
    """Записи хвоста транскрипта; битые строки пропускаются."""
    size = path.stat().st_size
    with path.open("rb") as f:
        if size > TAIL_BYTES:
            f.seek(size - TAIL_BYTES)
        data = f.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]  # первая строка хвоста обрезана посередине
    records = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def human_text(record) -> str | None:
    """Текст настоящего сообщения человека; None — не человек (isMeta,
    ответ инструмента, уведомление о фоновой задаче, пустой текст).
    Человек и без текста: любой нетекстовый блок (изображение, документ)
    делает запись человечьей — возвращается пустая строка."""
    if record.get("type") != "user" or record.get("isMeta"):
        return None
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        text = content
        if not text.strip():
            return None
    elif isinstance(content, list):
        parts = []
        own_block = False
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                continue
            own_block = True
            if block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        if not own_block:
            return None  # только tool_result — ответ инструмента, не человек
        text = "\n".join(parts)
    else:
        return None
    if "<task-notification>" in text:
        return None
    return text.strip()


def record_key(record) -> str:
    """Устойчивый идентификатор записи: якорь цикла меняется вместе с ним."""
    for field in ("uuid", "timestamp"):
        value = record.get(field)
        if isinstance(value, (str, int, float)) and str(value):
            return f"{field}:{value}"
    blob = json.dumps(record, sort_keys=True, ensure_ascii=False)
    return "hash:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def turn_anchor(records) -> tuple[int | None, int | None, str] | None:
    """(индекс человека, индекс границы, ключ цикла) текущего хода.

    Ход — от последнего настоящего человека; если после последней
    compact_boundary человека нет — от самой границы. None — хода нет."""
    boundary_idx = None
    for i, record in enumerate(records):
        if record.get("type") == "system" and record.get("subtype") == "compact_boundary":
            boundary_idx = i
    start = boundary_idx + 1 if boundary_idx is not None else 0
    human_idx = None
    for i in range(start, len(records)):
        if human_text(records[i]) is not None:
            human_idx = i
    if human_idx is not None:
        anchor = records[human_idx]
    elif boundary_idx is not None:
        anchor = records[boundary_idx]
    else:
        return None
    return human_idx, boundary_idx, record_key(anchor)


def _content_texts(record) -> list[str]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [str(block.get("text") or "") for block in content
            if isinstance(block, dict) and block.get("type") == "text"]


def notified_ids(records) -> set[str]:
    """tool-use-id из уведомлений <task-notification> о завершённых задачах."""
    ids = set()
    for record in records:
        for text in _content_texts(record):
            ids.update(m.strip() for m in re.findall(r"<tool-use-id>([^<]+)</tool-use-id>", text))
    return ids


def iter_tool_uses(records):
    for record in records:
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                yield block


def norm_name(name) -> str:
    return str(name or "").rsplit(".", 1)[-1].lower()


def is_dispatch_use(block) -> bool:
    """Раздача работы: Agent/SendMessage/Workflow или Bash с hw-run task."""
    name = norm_name(block.get("name"))
    if name in DISPATCH_TOOLS:
        return True
    if name == "bash" and isinstance(block.get("input"), dict):
        return HW_RUN_MARK in str(block["input"].get("command") or "")
    return False


def dispatch_in_turn(records, human_idx, boundary_idx) -> bool:
    start = human_idx if human_idx is not None else boundary_idx
    if start is None:
        return False
    return any(is_dispatch_use(block) for block in iter_tool_uses(records[start + 1:]))


def background_pending(records) -> bool:
    """Запущенный в фоне Agent, о завершении которого уведомления ещё не было."""
    notified = notified_ids(records)
    for block in iter_tool_uses(records):
        if norm_name(block.get("name")) != "agent":
            continue
        input_ = block.get("input")
        if not isinstance(input_, dict) or input_.get("run_in_background") is not True:
            continue
        if str(block.get("id") or "") not in notified:
            return True
    return False


def usage_total(usage) -> int | None:
    """Сумма известных полей usage; None — usage неизвестен: ни одно из трёх
    полей не целое неотрицательное число (bool не считается числом)."""
    if not isinstance(usage, dict):
        return None
    known = []
    for field in USAGE_FIELDS:
        value = usage.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            known.append(value)
    return sum(known) if known else None


def last_usage_total(records) -> int | None:
    """Сумма числовых полей usage последнего assistant-сообщения; None —
    usage неизвестен (нет сообщения или числовых полей нет)."""
    for record in reversed(records):
        if record.get("type") != "assistant":
            continue
        message = record.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        return usage_total(usage)
    return None


def compact_ceiling() -> int:
    """autoCompactWindow из $HOME/.claude/settings.json + 200000, не больше 850000."""
    window = DEFAULT_WINDOW
    try:
        data = json.loads((Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8"))
        value = data.get("autoCompactWindow")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            window = value
    except (OSError, ValueError):
        pass
    return min(window + CEILING_MARGIN, CEILING_MAX)


def pre_compact(payload: dict) -> str:
    if payload.get("trigger") != "auto":
        return ""
    if agent_id_of(payload) is not None:
        return ""
    transcript = payload.get("transcript_path") or payload.get("transcriptPath")
    if not isinstance(transcript, str) or not transcript:
        return ""
    records = read_tail_records(Path(transcript))
    anchor = turn_anchor(records)
    if anchor is None:
        return ""
    human_idx, boundary_idx, cycle_key = anchor
    path = state_path(payload.get("session_id"))
    if path is None:
        return ""  # негде держать состояние — не откладывать
    decision = {"out": ""}

    def mutate(state) -> dict | None:
        if state.get("cycle") != cycle_key:  # новый ход/после сжатия — счётчик в ноль
            state["cycle"] = cycle_key
            state["deferrals"] = 0
        deferrals = int(state.get("deferrals") or 0)
        if dispatch_in_turn(records, human_idx, boundary_idx):
            state["deferrals"] = 0  # раздача была: разрешить и сбросить цикл
            state["pending_reminder"] = False
            return state
        if background_pending(records) or deferrals >= MAX_DEFERRALS:
            return None  # исполнители работают или предел отсрочек — разрешить
        usage = last_usage_total(records)
        if usage is None or usage >= compact_ceiling():
            return None  # измерять нечем или контекст уже полон — разрешить
        state["deferrals"] = deferrals + 1  # нераспределённая работа — отложить
        state["pending_reminder"] = True
        decision["out"] = BLOCK_JSON
        return state

    if update_state(path, mutate) is None:
        return ""  # сбой состояния — не блокировать
    return decision["out"]


def post_tool_use(payload: dict) -> str:
    if agent_id_of(payload) is not None:
        return ""
    path = state_path(payload.get("session_id"))
    if path is None:
        return ""
    tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    name = norm_name(payload.get("tool_name") or payload.get("toolName"))
    command = str(tool_input.get("command") or "")
    dispatched = name in DISPATCH_TOOLS or (name == "bash" and HW_RUN_MARK in command)
    decision = {"out": ""}

    def mutate(state) -> dict | None:
        if dispatched:
            if state.get("deferrals") or state.get("pending_reminder"):
                state["deferrals"] = 0  # раздача — цикл обнулён, вывода нет
                state["pending_reminder"] = False
                return state
            return None
        if state.get("pending_reminder"):
            state["pending_reminder"] = False  # напоминание ровно один раз
            decision["out"] = json.dumps(
                {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                        "additionalContext": REMINDER}},
                ensure_ascii=False)
            return state
        return None

    if update_state(path, mutate) is None:
        return ""
    return decision["out"]


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if isinstance(payload, dict):
            event = payload.get("hook_event_name")
            if event == "PreCompact":
                out = pre_compact(payload)
            elif event == "PostToolUse":
                out = post_tool_use(payload)
            else:
                out = ""
            if out:
                print(out)
    except Exception:
        return 0  # fail-open: собственный сбой никогда не блокирует сжатие
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
