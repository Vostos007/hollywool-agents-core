#!/usr/bin/env python3
"""Read-only projection of sibling orchestrators, active hw-run jobs, and hw-board claims.

Design constraints (ECC unified-work-queue + astra-pi review 09.12.2026):
- Zero writes, zero new task DB, zero side effects (never invokes `hw-run list` which can
  mutate/reap stale jobs; opens hw-board SQLite strictly in `mode=ro`).
- Repo identity by canonical `git-common-dir`; worktree and branch reported separately.
- Zero untrusted free text (`title`, `lastAssistantMessage`, board `task` are NEVER read
  or emitted) to prevent secret leakage and cross-session prompt injection.
- Place card (incident 10.12): the radar opens with `[Ты] <shell> | <repo> | <branch> |
  заявки: …` and lists live hw-board sessions of OTHER repos under `[Другие проекты]`,
  so an orchestrator sees structurally who already leads the requested work elsewhere.
- Claim holder (review PR #796 + round 3): the CURRENT `entries.owner` of the board
  record — after `hw-board handoff` the claim follows the holder, not the record id;
  the `[Ты]` card, the peers claims list and the gate/hw-run check all resolve
  own/foreign by `entries.owner`. A board read error surfaces as
  `board: недоступна`, never as silently empty claims.
- Claim dispatch rule (round 3, shared): `entity_mentioned` / `foreign_claim_in_text`
  / `claim_conflict_reason` are the ONE rule used by both the PreToolUse gate
  (Agent/Task) and `hw-run task` itself (after reading the prompt/brief, before
  launching) — tools/hw-run/hw_run.py.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.parse
from typing import Any

HW_BOARD_LEASE_SECONDS = 1800
MAX_RADAR_BYTES = 700
MAX_SEND_BYTES = 2000
ORCA_TIMEOUT_S = 1.5
ORCA_SEND_TIMEOUT_S = 10.0
GIT_TIMEOUT_S = 1.5
VALID_KINDS = ("fyi", "coord", "handoff")
REPLY_TO_RE = re.compile(r"\A[0-9a-f]{6,16}\Z")
SHELL_ALIASES = {"agy": "antigravity"}
# (session variable, Shell): без сессии в payload решает первая непустая — тот же
# порядок, что у session_hook (tools/hw-board/session_hook.py).
SHELL_SESSION_VARS = (
    ("ANTIGRAVITY_CONVERSATION_ID", "agy"),
    ("CODEX_THREAD_ID", "codex"),
    ("CODEX_SESSION_ID", "codex"),
    ("CLAUDE_CODE_SESSION_ID", "claude"),
)
OTHER_PROJECTS_HINT = (
    "- новый запрос не по твоей ветке/заявке → владелец по веткам/заявкам выше или "
    "hw-board owner <слово>; передай (hw-peers send --kind handoff), сам не начинай"
)

# Очередь координатора H_H (PR #976): открытые hh:coordinator-задачи и
# недоставленные записи fallback-файла inbox'а. Только чтение кэша и
# отсроченный дочерний процесс обновления: gh не вызывается на пути промпта,
# любая ошибка — просто нет строки, исключение наружу не выходит.
HH_COORDINATOR_REPO = "Vostos007/hollywool-agents"
HH_COORDINATOR_LABEL = "hh:coordinator"
HH_QUEUE_CACHE_MAX_AGE_S = 600.0
HH_QUEUE_REFRESH_TIMEOUT_S = 25
HH_QUEUE_RETRY_S = 60.0  # следующая попытка после начатой: идущая ещё пишет, неудачная не повторяется каждой командой

# --- правило совпадения сущности заявки (гейт Agent/Task и hw-run task — одно) ---
# Инцидент 10.12 + раунд 3 PR #796: раздачу через `hw-run task` проверяет сам hw-run
# (после чтения промпта/брифа, до запуска), PreToolUse-гейт — только Agent/Task;
# правило совпадения текста с сущностью живой заявки живёт здесь, рядом с живыми
# заявками, чтобы не разъехалось между проверяющими.
COMMON_SEGMENTS = frozenset({"main", "master", "dev", "test", "fix", "docs", "app", "api"})
MIN_SEGMENT_CHARS = 4
# Сущность или её ветка-часть как отдельное слово/сегмент: не прилегает к буквам,
# цифрам, «_» и «-» (kits-v2 — уже другая сущность); «/» и «:» — границы сегментов.
_NEEDLE_BOUND_L = r"(?<![\w-])"
_NEEDLE_BOUND_R = r"(?![\w-])"


def _git_env() -> dict[str, str]:
    """Окружение git без унаследованных GIT_*: GIT_DIR/GIT_WORK_TREE/GIT_COMMON_DIR
    вызывающего иначе переопределяют `git -C <путь>` (#804)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _git_common_dir(path: str | pathlib.Path, timeout_s: float = GIT_TIMEOUT_S) -> str:
    try:
        p = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            timeout=timeout_s,
            env=_git_env(),
        )
        # Байты пути как напечатал git, снимается только его завершающий b"\n": strip()
        # и текстовый режим сводили «shop.git », «shop.git\r» к «shop.git» (#804).
        out = p.stdout[:-1] if p.stdout.endswith(b"\n") else p.stdout
        if p.returncode == 0 and out:
            return str(pathlib.Path(os.fsdecode(out)).resolve())
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _dir_identity(path: str) -> tuple[int, int] | None:
    """(st_dev, st_ino) каталога: межпроектная сверка репозиториев по объекту, не по строке."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


def _repo_root_from_common(common_dir: str) -> str:
    if not common_dir:
        return ""
    p = pathlib.Path(common_dir)
    return str(p.parent if p.name == ".git" else p)


def _git_branch(cwd: str) -> str:
    """Текущая ветка сессии; пусто при любом сбое git (карточка поставит «—»)."""
    try:
        p = subprocess.run(
            ["git", "-C", str(cwd), "branch", "--show-current"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            env=_git_env(),
        )
        if p.returncode == 0:
            return p.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def hh_queue_cache_path() -> pathlib.Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(pathlib.Path.home() / ".cache")
    return pathlib.Path(base) / "hw-peers" / "hh-coordinator-open.json"


def hh_fallback_path() -> pathlib.Path:
    return pathlib.Path.home() / ".local" / "state" / "hh" / "coordinator-inbox.jsonl"


def _spawn_hh_queue_refresh(cache_path: pathlib.Path) -> None:
    """Отсроченное обновление кэша: отсоединённый, ограниченный по времени
    дочерний `gh` пишет временный файл и переименовывает его (атомарно);
    родитель не ждёт и ничего не читает из процесса. Нет gh — нет запуска."""
    if shutil.which("gh") is None:
        return
    tmp = cache_path.with_name(cache_path.name + ".tmp")
    try:  # временный файл — отметка начала; при успехе он становится кэшем
        if 0 <= time.time() - tmp.stat().st_mtime < HH_QUEUE_RETRY_S:
            return
    except OSError:
        pass
    try:
        tmp.touch(mode=0o600)
    except OSError:
        return  # писать некуда: дочерний процесс тоже не смог бы
    script = (f"timeout {HH_QUEUE_REFRESH_TIMEOUT_S} gh issue list --repo {HH_COORDINATOR_REPO}"
              f" --label {HH_COORDINATOR_LABEL} --state open --json number --limit 20"
              " > \"$1\" && mv \"$1\" \"$2\"")
    try:
        subprocess.Popen(
            ["sh", "-c", script, "sh", str(tmp), str(cache_path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
    except (OSError, subprocess.SubprocessError):
        pass


def _count_lines(path: pathlib.Path) -> int:
    """Только счёт строк, содержимое никуда не отдаётся; нет файла — 0."""
    try:
        with open(path, "rb") as fh:
            return sum(chunk.count(b"\n") for chunk in iter(lambda: fh.read(65536), b""))
    except OSError:
        return 0


def _read_hh_queue(now: float | None = None) -> dict[str, Any]:
    """Открытые hh:coordinator-задачи (кэш + запуск обновления при устаревании)
    и счёт недоставленных записей fallback-файла. Никогда не бросает и не ждёт."""
    now = time.time() if now is None else now
    open_issues: list[int] = []
    cpath = hh_queue_cache_path()
    try:
        stale = now - cpath.stat().st_mtime > HH_QUEUE_CACHE_MAX_AGE_S
    except OSError:
        stale = True  # кэша ещё нет: запускаем первое обновление
    if stale:
        _spawn_hh_queue_refresh(cpath)
    try:
        if cpath.stat().st_size <= 65536:
            rows = json.loads(cpath.read_text(encoding="utf-8"))
            if isinstance(rows, list):
                open_issues = sorted({int(r["number"]) for r in rows
                                      if isinstance(r, dict) and isinstance(r.get("number"), int)})[:20]
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return {"open": open_issues, "undelivered": _count_lines(hh_fallback_path())}


def _render_hh_queue(hq: dict[str, Any] | None) -> str:
    """`[Очередь H_H] 3 открытых: #12, #34; +2 не доставлено` — счёт и до двух
    номеров; нет ни открытых (известных), ни недоставленных — пустая строка."""
    hq = hq or {}
    open_issues = hq.get("open") or []
    undelivered = hq.get("undelivered") or 0
    parts: list[str] = []
    if open_issues:
        parts.append(f"{len(open_issues)} открытых: " + ", ".join(f"#{n}" for n in open_issues[:2]))
    if undelivered:
        parts.append(f"+{undelivered} не доставлено")
    return "[Очередь H_H] " + "; ".join(parts) if parts else ""


def board_session_key(data: dict, env: dict[str, str]) -> str:
    """Ключ записи hw-board для сессии, названной payload'ом или окружением; "" если нет.

    Тот же ключ, которым регистрирует session_hook: agy:<conversationId>,
    claude:<session_id>, codex:<session_id>. Payload важнее окружения; payload
    claude-формы считается Codex только с маркером Codex (семантика
    session_hook.session). Валидации идентификаторов здесь нет: чужой ключ
    просто ни с чем не совпадёт, а session_hook свой ключ ещё и проверяет.
    """
    conversation = data.get("conversationId")
    if isinstance(conversation, str) and conversation:
        return f"agy:{conversation}"
    sid = data.get("session_id")
    if isinstance(sid, str) and sid:
        nested_claude = "HW_BOARD_SHELL" not in env and sid == env.get("CLAUDE_CODE_SESSION_ID")
        shell = (
            "codex"
            if not nested_claude
            and (env.get("HW_BOARD_SHELL") == "codex" or "CODEX_THREAD_ID" in env or "CODEX_SESSION_ID" in env)
            else "claude"
        )
        return f"{shell}:{sid}"
    for var, shell in SHELL_SESSION_VARS:
        value = env.get(var)
        if value:
            return f"{shell}:{value}"
    return ""


def _word_in(text_low: str, needle: str) -> bool:
    pattern = re.compile(_NEEDLE_BOUND_L + re.escape(needle) + _NEEDLE_BOUND_R)
    return bool(pattern.search(text_low))


def entity_mentioned(text: str, entity: str) -> bool:
    """Полная сущность как слово/сегмент ЛИБО сегмент (часть после двоеточия,
    отдельное слово) вместе с именем проекта в том же тексте; короткие и общие
    сегменты не срабатывают вовсе: заявка `shopware:main` не запрещает «check the
    main menu», а `shopware:kits` блокирует «Shopware kits colour picker».
    Часть-репо (`shopware`) не needle; `worktree:` сравнивается только целиком."""
    if not entity:
        return False
    low = text.lower()
    if _word_in(low, entity.lower()):
        return True
    if entity.startswith("worktree:"):
        return False
    project, sep, segment = entity.partition(":")
    if not sep or not segment or segment.startswith("/"):
        return False
    if len(segment) < MIN_SEGMENT_CHARS or segment.lower() in COMMON_SEGMENTS:
        return False
    return _word_in(low, segment.lower()) and _word_in(low, project.lower())


def foreign_claim_in_text(text: str, self_key: str) -> dict[str, str] | None:
    """Первая живая заявка ДРУГОГО владельца, чья сущность упомянута в тексте;
    None — чужих совпадений нет. Держатель — текущий entries.owner. Ошибка чтения
    доски — исключение: вызывающий (гейт/hw-run) уходит в fail-open сам."""
    for claim in live_board_claims(self_key):
        entity = str(claim.get("entity") or "")
        if entity and entity_mentioned(text, entity):
            return {"entity": entity, "owner": str(claim.get("owner") or "")}
    return None


def claim_conflict_reason(entity: str, owner: str) -> str:
    """Один текст отказа для гейта Agent/Task и hw-run task."""
    return (
        f"сущность {entity} ведёт {owner}; передай ему (hw-peers send --kind handoff) "
        f"или получи передачу (hw-board handoff), сам не начинай"
    )


def _find_orca_cli() -> str:
    env_cmd = os.environ.get("ORCA_CLI_COMMAND", "").strip()
    if env_cmd and pathlib.Path(env_cmd).is_file():
        return env_cmd
    for candidate in (
        pathlib.Path.home() / ".config/orca/cli/bin/orca",
        pathlib.Path.home() / ".local/bin/orca-ide",
    ):
        if candidate.is_file():
            return str(candidate)
    # Круг 4 (P1): на хосте CLI установлен как /usr/bin/orca-ide — прежний
    # поиск молча возвращал пусто и выключал потолок/радар для всех запусков.
    for name in ("orca", "orca-ide", "orca-dev"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def _worktree_path_from_orca(worktree_id: str) -> str:
    """Абсолютный путь рабочего дерева из worktreeId Orca; иначе "". Селектор вида
    folder:<id> не путь: git -C раскрыл бы его от каталога процесса, и подложный
    <cwd>/folder:<id>/.git выдал бы чужую сессию за свой репозиторий."""
    if os.path.isabs(worktree_id):
        return worktree_id  # POSIX-путь может содержать «::» — целиком, не составной id
    path = worktree_id.split("::", 1)[1] if "::" in worktree_id else worktree_id
    return path if os.path.isabs(path) else ""


def _self_orca_id(env: dict[str, str]) -> str:
    """Свой id orca-сессии: первое непустое из ORCA_SESSION_ID, затем ORCA_AGENT_SESSION_ID
    (Orca кладёт id именно во вторую), без пробелов по краям и префикса orca_session_id:."""
    for key in ("ORCA_SESSION_ID", "ORCA_AGENT_SESSION_ID"):
        value = (env.get(key) or "").strip().removeprefix("orca_session_id:")
        if value:
            return value
    return ""


def _read_orca_peers(
    target_common: str,
    self_orca_id: str = "",
    *,
    include_done_s: int = 0,
    timeout_s: float = ORCA_TIMEOUT_S,
) -> tuple[list[dict[str, str]], str | None]:
    """Peers of the same git common dir. Self is excluded ONLY by the exact orca
    session id: with an empty ORCA_SESSION_ID (Claude hooks) there is no join key
    between the orca list and the shell session, and exclusion by (shell,
    worktree) would hide a real second session of the same shell in the same
    worktree (review PR #796) — an own orca entry may surface as a neighbor,
    which is the cheaper failure."""
    if not target_common:
        return [], None
    cli = _find_orca_cli()
    if not cli:
        return [], "orca_cli_unavailable"
    try:
        res = subprocess.run(
            [cli, "agent", "list", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        if res.returncode != 0:
            return [], f"orca_rc_{res.returncode}"
        payload = json.loads(res.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return [], "orca_error"
    # Orca иногда отвечает не словарем (например, `[]`): это не авария хука
    # (ревью PR #796, п.7) — пустой список соседей с маркером ошибки.
    if not isinstance(payload, dict):
        return [], "orca_error"
    result = payload.get("result")
    agents = result.get("agents") if isinstance(result, dict) else None
    if not isinstance(agents, list):
        return [], "orca_error"

    now_ms = time.time() * 1000.0
    peers: list[dict[str, str]] = []
    common_cache: dict[str, str] = {}

    for a in agents:
        if not isinstance(a, dict):
            continue
        if a.get("hostId", "local") != "local":
            continue
        sid = str(a.get("orcaSessionId") or "")
        if not sid or (self_orca_id and sid == self_orca_id):
            continue
        state = str(a.get("state") or "")
        if state != "working":
            if include_done_s <= 0 or state != "done":
                continue
            updated = float(a.get("updatedAt") or 0)
            if updated <= 0 or (now_ms - updated) > include_done_s * 1000.0:
                continue
        wt_path = _worktree_path_from_orca(str(a.get("worktreeId") or ""))
        if not wt_path:
            continue
        if target_common:
            if wt_path not in common_cache:
                common_cache[wt_path] = _git_common_dir(wt_path)
            if common_cache[wt_path] != target_common:
                continue
        peers.append(
            {
                "shell": str(a.get("agent") or "?"),
                "orca_id": sid,
                "state": state,
                "branch": str(a.get("workspace") or ""),
                "worktree": pathlib.Path(wt_path).name,
            }
        )
    peers.sort(key=lambda x: (0 if x["state"] == "working" else 1, x["shell"], x["orca_id"]))
    return peers, None


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _read_regular_json(path: pathlib.Path) -> dict[str, Any]:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
            return {}
        val = json.loads(path.read_text(encoding="utf-8"))
        return val if isinstance(val, dict) else {}
    except (OSError, ValueError):
        return {}


def _runner_alive(pid: Any, start: Any) -> bool:
    if not _pid_alive(pid) or not isinstance(start, int):
        return False
    try:
        fields = pathlib.Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
        return int(fields[19]) == start
    except (OSError, ValueError, IndexError):
        return False


def _read_active_hw_run_jobs(target_common: str) -> list[dict[str, str]]:
    if not target_common:
        return []
    root = pathlib.Path(
        os.environ.get("HW_RUN_JOBS")
        or (pathlib.Path(os.environ.get("XDG_STATE_HOME") or (pathlib.Path.home() / ".local/state")) / "hw-run/jobs")
    )
    if not root.is_dir():
        return []
    active: list[dict[str, str]] = []
    common_cache: dict[str, str] = {}
    now = time.time()

    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name, reverse=True)
    except OSError:
        return []

    for job_dir in entries[:200]:
        if job_dir.is_symlink() or not job_dir.is_dir() or not job_dir.name.startswith("job-"):
            continue
        # Finished jobs have result.json -> skip fast without reading.
        if (job_dir / "result.json").exists():
            continue
        status = _read_regular_json(job_dir / "status.json")
        state = str(status.get("state") or "")
        if state in ("done", "failed", "cancelled", "canceled"):
            continue
        pid = status.get("pid")
        started_at = float(status.get("started_at") or 0)
        # Treat explicit running/starting with alive pid (or very fresh starting < 60s) as active.
        is_live = (_pid_alive(pid) or (state in ("running", "starting") and
                   _runner_alive(status.get("runner_pid"), status.get("runner_start")))
                   or (state == "starting" and started_at > 0 and (now - started_at) < 60))
        if not is_live:
            continue
        req = _read_regular_json(job_dir / "request.json")
        cwd = str(req.get("workdir") or status.get("workdir") or "")
        if target_common:
            if not cwd:
                continue
            if cwd not in common_cache:
                common_cache[cwd] = _git_common_dir(cwd)
            if common_cache[cwd] != target_common:
                continue
        active.append(
            {
                "job_id": job_dir.name,
                "agent": str(req.get("agent") or status.get("agent") or "?"),
                "mode": str(req.get("task_mode") or req.get("mode") or status.get("mode") or "?"),
                "state": state or "running",
                "owner": str(req.get("owner") or status.get("owner") or "")[:20],
                "task_id": str(req.get("task_id") or status.get("task_id") or ""),
            }
        )
    return active


def _board_db_path() -> pathlib.Path:
    return pathlib.Path(
        os.environ.get("HW_BOARD_DB")
        or (pathlib.Path(os.environ.get("XDG_STATE_HOME") or (pathlib.Path.home() / ".local/state")) / "hw-board/board.db")
    )


def _board_regular_file(path: pathlib.Path, error_out: list[str] | None) -> bool:
    try:
        mode = path.lstat().st_mode
        if stat.S_ISREG(mode):
            return True
        if error_out is not None:
            error_out.append("board path is not a regular file")
    except FileNotFoundError:
        return False
    except OSError as exc:
        if error_out is not None:
            error_out.append(f"{type(exc).__name__}: {str(exc)[:120]}")
    return False


def _read_live_board_records(
    target_common: str = "", error_out: list[str] | None = None
) -> list[dict[str, Any]]:
    """Живые записи hw-board: эксклюзивные и наблюдаемые заявки различаются.
    Без фильтра по репо, когда
    target_common пуст. Никакого free text: только структурные поля (id, kind, repo,
    branch, owner, claims). Ошибка SQLite (включая ожидание блокировки) — не пустой
    список молча: причина попадает в error_out (ревью PR #796, п.6)."""
    db_path = _board_db_path()
    if not _board_regular_file(db_path, error_out):
        return []
    now = time.time()
    try:
        uri = f"file:{urllib.parse.quote(str(db_path.resolve()), safe='/')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN")
            rows = conn.execute(
                """
                SELECT id, kind, repo, branch, owner, status, heartbeat, CAST(claims AS BLOB) AS claims
                FROM entries ORDER BY heartbeat DESC, id
                """
            ).fetchall()
            held = conn.execute("SELECT entity, owner FROM claims").fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        if error_out is not None:
            error_out.append(f"{type(exc).__name__}: {str(exc)[:120]}")
        return []

    table_claims: dict[str, set[str]] = {}
    for h in held:
        table_claims.setdefault(str(h["owner"]), set()).add(str(h["entity"]))

    target_root = _repo_root_from_common(target_common)
    common_cache: dict[str, str] = {}
    out: list[dict[str, Any]] = []
    for row in rows:
        status = row["status"]
        if status != "running":
            continue
        hb = row["heartbeat"]
        try:
            value = float(hb) if hb is not None else None
            if value is not None and not math.isfinite(value):
                raise ValueError("invalid heartbeat")
            fresh = value is not None and 0 <= now - value <= HW_BOARD_LEASE_SECONDS
        except (ValueError, TypeError, OverflowError):
            if error_out is not None:
                error_out.append("invalid board heartbeat")
            return []
        if not fresh:
            continue
        repo = str(row["repo"] or "")
        if target_common:
            if not repo:
                continue
            if repo != target_root:
                if repo not in common_cache:
                    common_cache[repo] = _git_common_dir(repo)
                if common_cache[repo] != target_common:
                    continue
        try:
            registered = json.loads(row["claims"] or "[]")
            if not isinstance(registered, list) or not all(isinstance(c, str) for c in registered):
                raise ValueError("invalid claims")
        except (ValueError, TypeError, RecursionError):
            if error_out is not None:
                error_out.append("invalid board claims")
            registered = []
        exclusive = table_claims.get(str(row["id"]), set())
        observed = {str(c) for c in registered if isinstance(c, str)} - exclusive
        claims = sorted(exclusive) + [f"~{c}" for c in sorted(observed)]
        out.append(
            {
                "id": str(row["id"]),
                "kind": str(row["kind"] or ""),
                "repo": repo,
                "branch": str(row["branch"] or ""),
                "owner": str(row["owner"] or ""),
                "claims": claims,
                "exclusive_claims": sorted(exclusive),
            }
        )
    return out


def live_board_claims(self_session_key: str = "") -> list[dict[str, str]]:
    """Живые заявки hw-board по всем репо: [{entity, owner}], свои исключены.
    Держатель — текущий entries.owner записи: после `hw-board handoff` (owner
    меняется, id остаётся) заявка следует за новым владельцем, а не за id записи
    (ревью PR #796, п.2). Ошибка чтения доски — исключение, а не пустой список
    молча: вызывающий гейт уходит в fail-open со строкой в stderr."""
    errors: list[str] = []
    claims: list[dict[str, str]] = []
    for rec in _read_live_board_records("", error_out=errors):
        owner = str(rec["owner"] or "")
        if self_session_key and owner == self_session_key:
            continue  # своя заявка на ту же сущность — пропуск
        for entity_value in rec["exclusive_claims"]:
            claims.append({"entity": entity_value, "owner": owner})
    fatal_errors = [e for e in errors if e != "invalid board claims"]
    if fatal_errors:
        raise RuntimeError(f"board unavailable: {fatal_errors[0][:120]}")
    if errors:
        print("hw-peers: board содержит повреждённые наблюдения", file=sys.stderr)
    return claims


def _read_active_board_claims(
    target_common: str, self_session_key: str = "", error_out: list[str] | None = None
) -> list[dict[str, str]]:
    db_path = _board_db_path()
    if not target_common or not _board_regular_file(db_path, error_out):
        return []
    target_root = _repo_root_from_common(target_common)
    now = time.time()
    claims: list[dict[str, str]] = []
    try:
        uri = f"file:{urllib.parse.quote(str(db_path.resolve()), safe='/')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        try:
            # Держатель — текущий entries.owner (после handoff заявка следует за
            # владельцем, а не за id записи); claims.owner — id записи-хозяина.
            rows = conn.execute(
                """
                SELECT c.entity, e.owner AS holder, e.repo, e.status, e.heartbeat
                FROM claims c
                LEFT JOIN entries e ON e.id = c.owner
                ORDER BY c.entity
                """
            ).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        if error_out is not None:
            error_out.append(f"{type(exc).__name__}: {str(exc)[:120]}")
        return []

    common_cache: dict[str, str] = {}
    for row in rows:
        status = row["status"]
        if status != "running":
            continue
        hb = row["heartbeat"]
        try:
            value = float(hb) if hb is not None else None
            if value is not None and not math.isfinite(value):
                raise ValueError("invalid heartbeat")
            fresh = value is not None and 0 <= now - value <= HW_BOARD_LEASE_SECONDS
        except (ValueError, TypeError, OverflowError):
            if error_out is not None:
                error_out.append("invalid board heartbeat")
            return []
        if not fresh:
            continue
        holder = str(row["holder"] or "")
        if self_session_key and holder == self_session_key:
            continue  # своя заявка — в карточке [Ты], не в списке соседей
        repo = str(row["repo"] or "")
        if target_common:
            if not repo:
                continue
            if repo != target_root:
                if repo not in common_cache:
                    common_cache[repo] = _git_common_dir(repo)
                if common_cache[repo] != target_common:
                    continue
        claims.append({"entity": str(row["entity"]), "owner": holder[:20]})
    return claims


def _self_shell(session_key: str, env: dict[str, str]) -> str:
    prefix = session_key.split(":", 1)[0] if ":" in session_key else ""
    if prefix in ("claude", "codex", "agy"):
        return SHELL_ALIASES.get(prefix, prefix)
    if env.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "antigravity"
    if env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID"):
        return "codex"
    if env.get("CLAUDE_CODE_SESSION_ID"):
        return "claude"
    return "orchestrator"


def _shell_of_board_record(rec: dict[str, Any]) -> str:
    prefix = rec["id"].split(":", 1)[0] if ":" in rec["id"] else ""
    if prefix in ("claude", "codex", "agy"):
        return SHELL_ALIASES.get(prefix, prefix)
    return rec["kind"] or "?"


def _other_projects(
    records: list[dict[str, Any]], target_common: str, self_session_key: str,
    common_cache: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Живые записи других репо, сгруппированные по имени репо; своя запись
    исключена — по текущему entries.owner (держатель после handoff), не по id."""
    target_root = _repo_root_from_common(target_common)
    if common_cache is None:
        common_cache = {}
    grouped: dict[str, dict[str, Any]] = {}
    for rec in records:
        if self_session_key and rec["owner"] == self_session_key:
            continue
        repo = rec["repo"]
        if not repo:
            continue
        if target_common:
            if repo == target_root:
                continue
            if repo not in common_cache:
                common_cache[repo] = _git_common_dir(repo)
            if common_cache[repo] == target_common:
                continue
        name = pathlib.Path(repo).name or repo
        entry = {
            "shell": _shell_of_board_record(rec),
            "branch": rec["branch"] or "?",
            "claims": rec["claims"],
        }
        grouped.setdefault(name, {"repo": name, "entries": []})["entries"].append(entry)
    return list(grouped.values())


def collect_snapshot(
    cwd: str,
    *,
    self_orca_id: str = "",
    self_session_key: str = "",
    include_done_s: int = 0,
    orca_timeout_s: float = ORCA_TIMEOUT_S,
) -> dict[str, Any]:
    common = _git_common_dir(cwd)
    repo_name = pathlib.Path(_repo_root_from_common(common)).name if common else pathlib.Path(cwd).name
    self_shell = _self_shell(self_session_key, dict(os.environ))
    peers, orca_err = _read_orca_peers(
        common,
        self_orca_id=self_orca_id,
        include_done_s=include_done_s,
        timeout_s=orca_timeout_s,
    )
    jobs = _read_active_hw_run_jobs(common)
    board_errors: list[str] = []
    claims: list[dict[str, str]] = []
    records = _read_live_board_records("", error_out=board_errors)
    repo_common: dict[str, str] = {}
    if common:
        target_root = _repo_root_from_common(common)
        for rec in records:
            repo = rec["repo"]
            if not repo or (self_session_key and rec["owner"] == self_session_key):
                continue
            if repo != target_root:
                if repo not in repo_common:
                    repo_common[repo] = _git_common_dir(repo)
                if repo_common[repo] != common:
                    continue
            claims.extend({"entity": c, "owner": rec["owner"][:20]} for c in rec["claims"])
    if board_errors:
        print(f"hw-peers: board недоступна ({board_errors[0]})", file=sys.stderr)
    # Карточка [Ты]: заявки — у записей, которыми владеешь СЕЙЧАС (entries.owner;
    # после handoff заявка у получателя, у прежнего владельца — нет). Владелец
    # может держать больше одной записи (своя + принятая): собираем объединение.
    self_claims: list[str] = []
    for rec in records:
        if self_session_key and rec["owner"] == self_session_key:
            self_claims.extend(c for c in rec["claims"] if c not in self_claims)
    other = _other_projects(records, common, self_session_key, repo_common)
    return {
        "hh_queue": _read_hh_queue(),
        "repo": repo_name,
        "git_common_dir": common,
        "self_orca_id": self_orca_id,
        "self_session_key": self_session_key,
        "self_shell": self_shell,
        "self_branch": _git_branch(cwd),
        "self_claims": self_claims,
        "peers": peers,
        "hw_run_active": jobs,
        "claims": claims,
        "other_projects": other,
        "orca_error": orca_err,
        # Доска недоступна (SQLite, блокировка): радар помечает это строкой
        # «board: недоступна» — а не показывает пустые заявки как отсутствие живых.
        "board_error": "недоступна" if board_errors else "",
    }


def _short_branch(branch: str, cap: int | None) -> str:
    encoded = branch.encode("utf-8")
    if cap is None or len(encoded) <= cap:
        return branch
    return encoded[:max(0, cap - 3)].decode("utf-8", errors="ignore") + "…"


def _render_other_projects(
    projects: list[dict[str, Any]], branch_cap: int | None, session_cap: int | None,
    with_observed: bool = True,
) -> str:
    """Строка [Другие проекты] с деградацией: укороченные ветки (обрезка с …) и/или
    меньше сессий на проект (+N); имя проекта и заявки остаются (ревью PR #796, п.5)."""
    parts: list[str] = []
    for proj in projects:
        entries = proj.get("entries") or []
        ordered = sorted(entries, key=lambda e: not any(not c.startswith("~") for c in e.get("claims", [])))
        shown = entries if session_cap is None else ordered[:session_cap]
        sessions: list[str] = []
        for e in shown:
            branch = _short_branch(e["branch"] or "?", branch_cap)
            claims_txt = ""
            if e.get("claims"):
                visible_claims = [c for c in e["claims"] if with_observed or not c.startswith("~")]
                rendered = ", ".join(visible_claims[:3])
                hidden_claims = len(e["claims"]) - len(visible_claims[:3])
                more = f" +{hidden_claims}" if hidden_claims else ""
                claims_txt = f" ({rendered}{more})"
            sessions.append(f"{e['shell']} {branch}{claims_txt}")
        hidden = len(entries) - len(shown)
        if hidden > 0:
            sessions.append(f"+{hidden}")
        parts.append(f"{proj['repo']}: " + (", ".join(sessions) or "—"))
    return "[Другие проекты] " + "; ".join(parts)


# Сначала убирается подсказка отправки, затем сокращаются ветки, локальные
# соседи и задания, сессии внешних проектов и, при необходимости, проекты.
_BRANCH_CAPS = (None, 24, 16, 12)
_PEER_SESSION_CAPS = ((4, None), (3, None), (2, None), (1, None), (0, None), (0, 3), (0, 2), (0, 1))


def _peer_lines(peers: list[dict[str, str]], cap: int | None) -> list[str]:
    shown = peers if cap is None else peers[:cap]
    lines = [
        f"- {p['shell']}:{p['orca_id'][:8]} ({p['state']}) | {p.get('branch') or p.get('worktree') or '?'}"
        f" | wt:{p.get('worktree') or '?'}"
        for p in shown
    ]
    hidden = len(peers) - len(shown)
    if hidden > 0:
        lines.append(f"+{hidden}")
    return lines


def _drop_project_index(entries: list[dict[str, Any]]) -> int:
    """Индекс проекта к отбрасыванию: последний БЕЗ заявок (проект с заявкой —
    до последнего); если заявки у всех — просто последний."""
    for i in range(len(entries) - 1, -1, -1):
        if not any(any(not c.startswith("~") for c in e.get("claims", [])) for e in (entries[i].get("entries") or [])):
            return i
    return len(entries) - 1


def format_radar(snap: dict[str, Any], max_bytes: int = MAX_RADAR_BYTES) -> str:
    peers = snap.get("peers") or []
    jobs = snap.get("hw_run_active") or []
    claims = snap.get("claims") or []
    other = snap.get("other_projects") or []
    board_error = snap.get("board_error") or ""
    hh_line = _render_hh_queue(snap.get("hh_queue"))
    if not peers and not jobs and not claims and not other and not board_error and not hh_line:
        return ""

    repo = snap.get("repo") or "?"
    # Карточка места (инцидент 10.12): первая строка всегда про себя.
    self_claims = snap.get("self_claims") or []

    # Раунд 3, п.8: без своего orca-id ключа стыковки с orca-записью нет (в записи
    # Orca нет поля с id сессии оболочки) — говорим это прямо, а не молчим.
    peers_header = f"[Peers in {repo}]"
    if peers and not (snap.get("self_orca_id") or ""):
        peers_header += " (своя orca-запись не исключена)"

    def render(branch_cap, peer_cap, session_cap, entries, with_msg, job_cap=None, with_hint=True,
               with_observed=True, show_counts=True) -> list[str]:
        own = sorted((c for c in self_claims if with_observed or not c.startswith("~")),
                     key=lambda c: c.startswith("~"))
        hidden_own = len(self_claims) - len(own[:6])
        rendered_own = ", ".join(own[:6]) + (f" +{hidden_own}" if hidden_own else "")
        own_branch = snap.get('self_branch') or '—'
        if branch_cap is not None and len(own_branch.encode("utf-8")) >= max(128, branch_cap):
            own_branch = _short_branch(own_branch, branch_cap)
        lines = [f"[Ты] {snap.get('self_shell') or '?'} | {repo} | {own_branch} "
                 f"| заявки: {rendered_own or '—'}"]
        if board_error:
            lines.append("board: недоступна")
        if hh_line:
            lines.append(hh_line)
        visible = sorted((c for c in claims if with_observed or not c['entity'].startswith('~')),
                         key=lambda c: c['entity'].startswith('~'))
        local_present = (visible or (claims and show_counts)
                         or (peers and (show_counts or peer_cap is None or peer_cap > 0))
                         or (jobs and (show_counts or job_cap is None or job_cap > 0)))
        if local_present:
            lines.append(peers_header)
            peer_lines = _peer_lines(peers, peer_cap)
            lines.extend(line for line in peer_lines if show_counts or not re.fullmatch(r"\+\d+", line))
            for j in (jobs if job_cap is None else jobs[:job_cap]):
                tid = f" task:{j['task_id']}" if j.get("task_id") else ""
                lines.append(f"- hw-run {j['job_id']} ({j['agent']}/{j['mode']} {j['state']}){tid}")
            if show_counts and job_cap is not None and len(jobs) > job_cap:
                lines.append(f"+{len(jobs) - job_cap} hw-run")
            if visible or (claims and show_counts):
                rendered = ", ".join(f"{c['entity']}({c['owner']})" for c in visible[:6])
                hidden = len(claims) - len(visible[:6])
                more = f" +{hidden}" if hidden and show_counts else ""
                lines.append(f"- claims: {rendered}{more}")
            if peers and with_msg:
                lines.append(
                    '- msg: hw-peers send <shell|id> "<text>" --kind fyi|coord|handoff (fyi/reply_to: no reply)')
        if entries:
            lines.append(_render_other_projects(entries, branch_cap, session_cap, with_observed))
            if with_hint:
                lines.append(OTHER_PROJECTS_HINT)
        return lines

    def fits(lines: list[str]) -> bool:
        return len("\n".join(lines).encode("utf-8")) <= max_bytes

    entries = list(other)
    # Сначала полный вид, затем без подсказки отправки и с сокращением веток.
    lines = render(None, None, None, entries, True)
    if fits(lines):
        return "\n".join(lines)
    for branch_cap in _BRANCH_CAPS:
        lines = render(branch_cap, None, None, entries, False)
        if fits(lines):
            return "\n".join(lines)
    # Локальные соседи и задания сворачиваются в +N, затем внешние сессии.
    for peer_cap, session_cap in _PEER_SESSION_CAPS:
        if session_cap is not None:
            break
        lines = render(12, peer_cap, session_cap, entries, False, job_cap=peer_cap)
        if fits(lines):
            return "\n".join(lines)
    has_observations = (any(c.startswith("~") for c in self_claims)
                        or any(c['entity'].startswith("~") for c in claims)
                        or any(c.startswith("~") for p in entries for e in p.get("entries", [])
                               for c in e.get("claims", [])))
    multiple_exclusive = any(sum(any(not c.startswith("~") for c in e.get("claims", []))
                                 for e in p.get("entries", [])) > 1 for p in entries)
    if has_observations or multiple_exclusive:
        lines = render(12, 0, None, entries, False, job_cap=0, with_hint=False, with_observed=False)
        if fits(lines):
            return "\n".join(lines)
    protected_cap = max((sum(any(not c.startswith("~") for c in e.get("claims", []))
                             for e in p.get("entries", [])) for p in entries), default=0)
    if protected_cap:
        lines = render(12, 0, protected_cap, entries, False, job_cap=0,
                       with_hint=False, with_observed=False)
        if fits(lines):
            return "\n".join(lines)
        lines = render(12, 0, protected_cap, entries, False, job_cap=0,
                       with_hint=False, with_observed=False, show_counts=False)
        if fits(lines):
            return "\n".join(lines)
    for peer_cap, session_cap in _PEER_SESSION_CAPS:
        if session_cap is None:
            continue
        lines = render(12, peer_cap, session_cap, entries, False, job_cap=peer_cap,
                       with_hint=not has_observations, with_observed=False)
        if fits(lines):
            return "\n".join(lines)
        if multiple_exclusive and not has_observations:
            lines = render(12, peer_cap, session_cap, entries, False, job_cap=peer_cap,
                           with_hint=False, with_observed=False)
            if fits(lines):
                return "\n".join(lines)
    lines = render(12, 0, 1, entries, False, job_cap=0, with_hint=False, with_observed=False)
    if fits(lines):
        return "\n".join(lines)
    lines = render(12, 0, 1, entries, False, job_cap=0, with_hint=False, with_observed=False, show_counts=False)
    if fits(lines):
        return "\n".join(lines)
    # 4) проект отбрасывается (беззаявочный с конца первым, с заявкой — до
    # последнего), все уровни деградации пробуются заново; подсказка живёт
    # только вместе с хотя бы одним репо
    while entries:
        entries.pop(_drop_project_index(entries))
        for branch_cap in _BRANCH_CAPS:
            lines = render(branch_cap, None, None, entries, False, with_hint=False, with_observed=False)
            if fits(lines):
                return "\n".join(lines)
        for peer_cap, session_cap in (*_PEER_SESSION_CAPS, (0, 1)):
            lines = render(12, peer_cap, session_cap, entries, False, job_cap=peer_cap, with_hint=False,
                           with_observed=False)
            if fits(lines):
                return "\n".join(lines)
        lines = render(12, 0, 1, entries, False, job_cap=0, with_hint=False,
                       with_observed=False, show_counts=False)
        if fits(lines):
            return "\n".join(lines)
    # последний рубеж: жадная обрезка хвоста самого сжатого вида (карточка [Ты]
    # остаётся, если помещается сама)
    lines = render(12, 0, 1, [], False, job_cap=0, with_hint=False, with_observed=False, show_counts=False)
    out_lines: list[str] = []
    for line in lines:
        candidate = "\n".join([*out_lines, line])
        if len(candidate.encode("utf-8")) > max_bytes:
            break
        out_lines.append(line)
    return "\n".join(out_lines)


def _is_worker_or_sandbox(env: dict[str, str]) -> bool:
    return bool(env.get("HW_RUN_JOB_ID") or env.get("HW_RUN_CONFINEMENT"))


def _detect_self_shell(agents: list[dict[str, Any]], self_orca_id: str, env: dict[str, str]) -> str:
    for a in agents:
        if isinstance(a, dict) and str(a.get("orcaSessionId") or "") == self_orca_id:
            agent = str(a.get("agent") or "").strip()
            if agent:
                return agent
    if env.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "antigravity"
    if env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID"):
        return "codex"
    if env.get("CLAUDE_CODE_SESSION_ID"):
        return "claude"
    return "orchestrator"


_HEADER_UNSAFE_RE = re.compile(r"[^\w.()+:-]")
HEADER_FIELD_MAX = 64


def _header_field(value: str) -> str:
    """Поле заголовка конверта по белому списку: буквы, цифры и . ( ) + : - _; всё прочее
    (], [, =, пробел, перевод строки) — «_», длина до HEADER_FIELD_MAX. Обычные имена
    (hollywool-agents, claude) не меняются."""
    return _HEADER_UNSAFE_RE.sub("_", value)[:HEADER_FIELD_MAX] or "_"


def build_envelope(fields: list[tuple[str, str]], body: str) -> str:
    """Единственный построитель конверта: каждое значение — через _header_field,
    заголовок — ровно одна строка."""
    header = "[HW-PEER " + " ".join(f"{key}={_header_field(value)}" for key, value in fields) + "]"
    if "\n" in header or "\r" in header:  # белый список выше не пропускает переводов строк
        raise ValueError("header must be one line")
    return f"{header}\n{body}\n[/HW-PEER]"


def _sanitize_message(text: str) -> tuple[str, str | None]:
    cleaned = "".join(ch for ch in text if ch in ("\n", "\t") or (ord(ch) >= 32 and ord(ch) != 127))
    cleaned = cleaned.replace("[/HW-PEER]", "[/HW_PEER]").strip()
    if not cleaned:
        return "", "empty_message"
    if len(cleaned.encode("utf-8")) > MAX_SEND_BYTES:
        return "", f"message_too_long_max_{MAX_SEND_BYTES}_bytes"
    return cleaned, None


def _list_live_orca_agents(cli: str, timeout_s: float = 3.0) -> tuple[list[dict[str, Any]], str | None]:
    try:
        res = subprocess.run(
            [cli, "agent", "list", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        if res.returncode != 0:
            return [], f"orca_list_rc_{res.returncode}"
        payload = json.loads(res.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return [], "orca_list_error"
    agents = (payload.get("result") or {}).get("agents") or []
    return [a for a in agents if isinstance(a, dict)], None


def send_preflight(
    target: str,
    include_idle: bool = False,
    cwd: str = "",
    *,
    kind: str = "coord",
    reply_to: str = "",
    message: str | None = None,
    env: dict[str, str] | None = None,
    context: dict[str, Any] | None = None,
    cli: str = "",
    agents: list | None = None,
    to_repo: str = "",
) -> tuple[bool, str | None]:
    """Все проверки send_peer_message до фактической отправки — одна
    реализация (send_peer_message вызывает send_preflight и при ok досылает
    конверт). Возвращает (ok, причина) — причины те же, что error квитанции
    send: forbidden_in_worker_or_sandbox, invalid_kind, invalid_reply_to,
    missing_self_orca_id, пустой/длинный текст (message=None — текст не
    проверяется: preflight адресата), orca_cli_unavailable, ошибки списка,
    self_session_*, cwd_repo_mismatch, empty_target, cannot_send_to_self,
    target_not_found, target_ambiguous, unsupported_target_kind; при to_repo ещё
    cross_repo_requires_handoff, cross_repo_idle_forbidden, to_repo_not_git,
    to_repo_is_own_repo.

    to_repo — явный путь в ЧУЖОЙ репозиторий (передача владельцу в его проекте, #804):
    только kind=handoff, только working-сессия; репозиторий получателя — по записи Orca
    его сессии, сверка с to_repo по (st_dev, st_ino) common dir, текущий каталог роли
    не играет. Без to_repo поведение прежнее.

    cli/agents передаются параметром (horcachat: один CLI и одно чтение
    agent list на всю квитанцию кода 3): пустой cli — прежний поиск
    _find_orca_cli; agents=None — собственное чтение списка, переданный
    снимок — agent list не читается заново (битые записи отфильтровываются).

    При ok заполняет context (если передан) данными для конверта: cli,
    self_orca, from_shell, repo_name, target_sid, target_shell, target_state,
    body; при частичных отказах — repo_name/candidates/target_kind.
    """
    run_env = dict(os.environ) if env is None else dict(env)
    if _is_worker_or_sandbox(run_env):
        return False, "forbidden_in_worker_or_sandbox"
    if kind not in VALID_KINDS:
        return False, f"invalid_kind:{kind}"
    if to_repo and kind != "handoff":
        return False, "cross_repo_requires_handoff"
    if to_repo and include_idle:
        return False, "cross_repo_idle_forbidden"
    if reply_to and not REPLY_TO_RE.fullmatch(reply_to):
        return False, "invalid_reply_to"

    self_orca = _self_orca_id(run_env)
    if not self_orca:
        return False, "missing_self_orca_id"

    body = ""
    if message is not None:
        body, body_err = _sanitize_message(message)
        if body_err:
            return False, body_err

    cli = cli or _find_orca_cli()
    if not cli:
        return False, "orca_cli_unavailable"

    if agents is None:
        agents, list_err = _list_live_orca_agents(cli)
        if list_err:
            return False, list_err
    else:
        # переданный снимок (одно чтение agent list): битые записи не считаются
        agents = [a for a in agents if isinstance(a, dict)]

    self_matches = [
        a for a in agents if a.get("hostId") == "local" and str(a.get("orcaSessionId") or "") == self_orca
    ]
    if not self_matches:
        return False, "self_session_not_found_in_orca"
    if len(self_matches) > 1:
        return False, "self_session_ambiguous"
    self_rec = self_matches[0]
    from_shell = str(self_rec.get("agent") or "").strip()
    self_wt = _worktree_path_from_orca(str(self_rec.get("worktreeId") or ""))
    target_common = _git_common_dir(self_wt) if self_wt else ""
    if not from_shell or not target_common:
        return False, "self_session_missing_repo_context"

    # межпроектная отправка всегда сверяет каталог отправителя: пустой cwd — текущий каталог
    check_cwd = cwd or (os.getcwd() if to_repo else "")
    if check_cwd:
        cwd_common = _git_common_dir(check_cwd)
        if cwd_common != target_common:
            return False, "cwd_repo_mismatch"

    repo_name = pathlib.Path(_repo_root_from_common(target_common)).name
    to_repo_name = ""
    match_identity: tuple[int, int] | None = None
    if to_repo:
        to_common = _git_common_dir(to_repo)
        match_identity = _dir_identity(to_common) if to_common else None
        if match_identity is None:
            return False, "to_repo_not_git"
        if match_identity == _dir_identity(target_common):
            return False, "to_repo_is_own_repo"
        to_repo_name = pathlib.Path(_repo_root_from_common(to_common)).name

    raw_target = target.strip().removeprefix("orca_session_id:")
    if not raw_target:
        return False, "empty_target"
    norm_shell = SHELL_ALIASES.get(raw_target.lower(), raw_target.lower())

    if raw_target == self_orca or (len(raw_target) >= 6 and self_orca.startswith(raw_target)):
        return False, "cannot_send_to_self"

    common_cache: dict[str, str] = {}
    same_repo: list[dict[str, Any]] = []
    for a in agents:
        if a.get("hostId") != "local":
            continue
        sid = str(a.get("orcaSessionId") or "")
        if not sid or sid == self_orca:
            continue
        state = str(a.get("state") or "")
        if state != "working" and not (include_idle and state == "done"):
            continue
        wt_path = _worktree_path_from_orca(str(a.get("worktreeId") or ""))
        if not wt_path:
            continue
        if wt_path not in common_cache:
            common_cache[wt_path] = _git_common_dir(wt_path)
        if match_identity is not None:
            peer_common = common_cache[wt_path]
            if not peer_common or _dir_identity(peer_common) != match_identity:
                continue
        elif common_cache[wt_path] != target_common:
            continue
        same_repo.append(a)

    exact = [a for a in same_repo if str(a.get("orcaSessionId") or "") == raw_target]
    if exact:
        matches = exact
    elif len(raw_target) >= 6 and any(str(a.get("orcaSessionId") or "").startswith(raw_target) for a in same_repo):
        matches = [a for a in same_repo if str(a.get("orcaSessionId") or "").startswith(raw_target)]
    else:
        matches = [a for a in same_repo if str(a.get("agent") or "").lower() == norm_shell]

    if not matches:
        if context is not None:
            context["repo_name"] = to_repo_name or repo_name
        return False, "target_not_found"
    if len(matches) > 1:
        if context is not None:
            context["repo_name"] = to_repo_name or repo_name
            context["candidates"] = [
                f"{a.get('agent')}:{str(a.get('orcaSessionId') or '')[:8]}" for a in matches
            ]
        return False, "target_ambiguous"

    chosen = matches[0]
    if str(chosen.get("kind") or "") != "chat":
        if context is not None:
            context["target_kind"] = str(chosen.get("kind") or "")
        return False, "unsupported_target_kind"

    if context is not None:
        context.update(
            {
                "cli": cli,
                "self_orca": self_orca,
                "from_shell": from_shell,
                "repo_name": repo_name,
                "to_repo_name": to_repo_name,
                "target_sid": str(chosen["orcaSessionId"]),
                "target_shell": str(chosen.get("agent") or "?"),
                "target_state": str(chosen.get("state") or "?"),
                "body": body,
            }
        )
    return True, None


def send_peer_message(
    target: str,
    message: str,
    *,
    kind: str = "coord",
    reply_to: str = "",
    cwd: str = "",
    include_idle: bool = False,
    env: dict[str, str] | None = None,
    to_repo: str = "",
) -> dict[str, Any]:
    ctx: dict[str, Any] = {}
    ok, preflight_err = send_preflight(
        target,
        include_idle=include_idle,
        cwd=cwd,
        kind=kind,
        reply_to=reply_to,
        message=message,
        env=env,
        context=ctx,
        to_repo=to_repo,
    )
    if not ok:
        result: dict[str, Any] = {"ok": False, "error": preflight_err}
        if preflight_err == "target_not_found":
            result["repo"] = ctx.get("repo_name")
            if not to_repo:
                result["hint"] = ("Owner in another project? Handoff there: "
                                  "--kind handoff --to-repo <path to that repo>.")
        elif preflight_err == "target_ambiguous":
            result["repo"] = ctx.get("repo_name")
            result["candidates"] = ctx.get("candidates") or []
        elif preflight_err == "unsupported_target_kind":
            result["target_kind"] = ctx.get("target_kind")
            result["hint"] = "Use `orca orchestration send` for terminal agents; --interrupt is not used here."
        return result

    cli = ctx["cli"]
    self_orca = ctx["self_orca"]
    from_shell = ctx["from_shell"]
    repo_name = ctx["repo_name"]
    target_sid = ctx["target_sid"]
    target_shell = ctx["target_shell"]
    target_state = ctx["target_state"]
    body = ctx["body"]

    msg_id = secrets.token_hex(4)
    reply_val = reply_to or "none"
    fields = [("id", msg_id), ("kind", kind), ("from", f"{from_shell}:{self_orca[:8]}"),
              ("repo", repo_name), ("reply_to", reply_val)]
    if ctx.get("to_repo_name"):
        fields.append(("to_repo", ctx["to_repo_name"]))
    envelope = build_envelope(fields, body)

    try:
        res = subprocess.run(
            [cli, "agent", "send", f"orca_session_id:{target_sid}", envelope, "--now", "--json"],
            capture_output=True,
            text=True,
            timeout=ORCA_SEND_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "orca_send_timeout_do_not_retry_blindly", "msg_id": msg_id}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"orca_send_exec_error:{exc}", "msg_id": msg_id}

    parsed: dict[str, Any] = {}
    try:
        parsed = json.loads(res.stdout) if res.stdout.strip() else {}
    except ValueError:
        parsed = {}

    if res.returncode != 0 or not parsed.get("ok"):
        return {
            "ok": False,
            "error": f"orca_send_failed_rc_{res.returncode}",
            "msg_id": msg_id,
            "target_orca_id": target_sid,
            "orca_response": parsed or (res.stderr.strip()[:300] or res.stdout.strip()[:300]),
        }

    result = parsed.get("result") or {}
    receipt = result.get("receipt") or {}
    return {
        "ok": True,
        "msg_id": msg_id,
        "kind": kind,
        "reply_to": reply_val,
        "from": f"{from_shell}:{self_orca[:8]}",
        "repo": repo_name,
        "to_repo": ctx.get("to_repo_name") or "",
        "target_orca_id": target_sid,
        "target_shell": target_shell,
        "target_state": target_state,
        "orca_status": str(result.get("status") or ""),
        "delivery": str(receipt.get("delivery") or ""),
        "request_id": str(receipt.get("requestId") or ""),
    }


def _print_json(out: dict[str, Any], indent: int | None = None, file: Any = None) -> None:
    """Квитанция печатается в ASCII-экранировании JSON: печать не зависит от кодировки
    потока (ascii, utf-8/surrogateescape) и имени каталога (суррогаты os.fsdecode), и
    после уже выполненной отправки потребитель всегда получает читаемую квитанцию."""
    print(json.dumps(out, ensure_ascii=True, indent=indent), file=file)


def _main_send(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="hw-peers send",
        description="Send an immediate non-queuing peer message via native `orca agent send --now`.",
    )
    ap.add_argument("target", help="Peer shell (claude/codex/agy), session prefix (>=6 chars), or full orca_session_id.")
    ap.add_argument("message", help="Concise message body (<=2000 UTF-8 bytes).")
    ap.add_argument("--kind", choices=VALID_KINDS, default="coord", help="Message kind: fyi | coord | handoff.")
    ap.add_argument("--reply-to", default="", help="Original msg_id when answering a coord/handoff message.")
    ap.add_argument("--cwd", default=os.getcwd(), help="Working directory (narrowing to this git repo).")
    ap.add_argument("--include-idle", action="store_true", help="Also allow matching idle (done) chat peers in this repo.")
    ap.add_argument("--to-repo", default="",
                    help="Path to ANOTHER git repo: handoff to the owner's live session there (only --kind handoff).")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON receipt.")
    args = ap.parse_args(argv)

    out = send_peer_message(
        args.target,
        args.message,
        kind=args.kind,
        reply_to=args.reply_to,
        cwd=args.cwd,
        include_idle=args.include_idle,
        to_repo=args.to_repo,
    )
    if args.json:
        _print_json(out, indent=2)
    elif out.get("ok"):
        print(
            f"sent id={out['msg_id']} kind={out['kind']} to={out['target_shell']}:{out['target_orca_id'][:8]} "
            f"({out['target_state']}) delivery={out['delivery']} request_id={out['request_id']}"
        )
    else:
        print(f"error: {out.get('error')} ", end="", file=sys.stderr)
        _print_json(out, file=sys.stderr)
    return 0 if out.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    if raw_argv and raw_argv[0] == "send":
        return _main_send(raw_argv[1:])

    ap = argparse.ArgumentParser(description="Read-only projection of sibling orchestrators, hw-run jobs, and claims.")
    ap.add_argument("--cwd", default=os.getcwd(), help="Working directory to identify the git repo.")
    ap.add_argument("--self-orca-id", default=_self_orca_id(os.environ), help="Exclude this Orca session ID.")
    ap.add_argument(
        "--self-session-key",
        default=board_session_key({}, dict(os.environ)),
        help="hw-board key of this session (claude:<sid>/codex:<sid>/agy:<conv>); default from env.",
    )
    ap.add_argument("--include-done-s", type=int, default=0, help="Also include done sessions updated within N seconds.")
    ap.add_argument("--json", action="store_true", help="Emit JSON snapshot.")
    args = ap.parse_args(argv)

    snap = collect_snapshot(
        args.cwd,
        self_orca_id=args.self_orca_id.removeprefix("orca_session_id:"),
        self_session_key=args.self_session_key,
        include_done_s=max(0, args.include_done_s),
    )
    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=2))
        return 0
    text = format_radar(snap)
    if text:
        print(text)
    else:
        print(f"[Peers in {snap['repo']}] none active")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
