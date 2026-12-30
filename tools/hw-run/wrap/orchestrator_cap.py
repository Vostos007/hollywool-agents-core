#!/usr/bin/env python3
"""Historical capacity diagnostics only. Since 2026-12-30 horcachat always
requests a fresh chat. The original contract below describes the former policy.

Потолок оркестраторов на репозиторий (решение владельца 11.12.2026, круг 5).

Правило: в одном репозитории (один git common dir, все его worktree вместе)
открыто не больше ОДНОГО оркестратора каждого семейства: claude, codex,
antigravity. Круг 5: правило применяется ТОЛЬКО в эстафете horcachat — новые
сессии-оркестраторы в репозитории порождает она (реплей транскриптов 04.12:
30 сессий Codex в shopware, все — «Продолжи работу по эстафете»). Прямые
запуски через интерфейс Orca и команды оболочки не ограничиваются: разбор
команд в хуке вёл в бесконечные круги ревью и убран (круги 1–4).

Модуль лежит рядом с bin/horcachat (tools/hw-run/wrap) и из хуков не
вызывается. Ошибка проверки не останавливает запуск (fail-open): правило про
нагрузку, не про безопасность, проверка идёт по снимку сессий, не замок.

- find_orca_cli(): CLI Orca — сначала hw_peers._find_orca_cli
  (ORCA_CLI_COMMAND-файл, ~/.config/orca/cli/bin/orca,
  ~/.local/bin/orca-ide, затем which), затем shutil.which по именам orca,
  orca-ide, orca-dev. На хосте CLI установлен как /usr/bin/orca-ide — без
  второго шага потолок молча выключен.
- read_snapshot(cli): одно чтение `orca agent list --json` — разобранный
  ответ Orca (словарь с result.agents/truncated); общий снимок для
  open_sessions(snapshot=...) и hw_peers.send_preflight(agents=...),
  чтобы квитанция кода 3 horcachat строилась по одному чтению списка.
- open_sessions(family, repo_path, budget, cli, snapshot): занятые сессии
  семейства family в репозитории repo_path — (список записей,
  предупреждение|None). cli/snapshot передаются параметром (пустой cli —
  прежний поиск find_orca_cli; snapshot=None — собственное чтение).
  Занятые:
  state working — всегда; state done — пока updatedAt не старше 7200 с
  (ровно 7200 с — занимает, 7200 с + 1 мс — уже нет); запись без
  orcaSessionId тоже занимает место (адреса для передачи нет). Порядок:
  working первым, затем самая свежая done. worktreeId folder:<id> — путь
  через orca worktree show; ошибка одной записи (любое исключение) — пропуск
  только этой записи; ответ agent list с truncated:true без совпадений —
  предупреждение (пустому списку верить нельзя). Бюджет исчерпан среди
  сканирования, но совпадение уже найдено — busy: записи и предупреждение
  «budget_exhausted» (список неполный), НЕ исключение; без совпадений —
  исключение, как раньше. Ошибка всего списка
  (hw_peers недоступны, не-репозиторий, нет CLI, таймаут/код/мусор от orca)
  — исключение CapError с причиной.
- cap_decision(family, repo_path, self_orca_id, cli, snapshot): решение
  для запуска нового оркестратора семейства family в repo_path — свободно |
  занято(адресаты, только_я) | неизвестно(причина). Сам вызывающий тоже
  занимает место; единственная занятая — он сам → только_я; при неполном
  списке (предупреждение open_sessions) только_я не утверждается.
- self_orca_id(): свой orca id сессии (ORCA_SESSION_ID/ORCA_AGENT_SESSION_ID).

Достижимость адресата для передачи задачи проверяет hw_peers.send_preflight
(ровно те проверки, что hw-peers send до фактической отправки): horcachat
предлагает send только прошедшим его.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]  # tools/hw-run/wrap → корень репо
sys.path.insert(0, str(ROOT / "tools" / "hw-peers"))

try:  # сломанная установка (нет tools/hw-peers рядом): fail-open
    import hw_peers  # noqa: E402
except Exception:  # pragma: no cover - живая установка без чекаута репо рядом
    hw_peers = None  # type: ignore[assignment]

# Семейство по id агента Orca. Всё прочее (pi, opencode, cursor, grok,
# hermes, zcode, неизвестные id) — не оркестратор.
FAMILY_BY_ID = {
    "claude": "claude",
    "claude-agent-teams": "claude",
    "codex": "codex",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "gemini": "antigravity",
}

# Порядок имён для shutil.which при поиске CLI Orca.
_CLI_WHICH_ORDER = ("orca", "orca-ide", "orca-dev")

# «Открыта и простаивает»: state done занимает место, пока updatedAt не старше
# 7200 с; ровно 7200 с — занимает, 7200 с + 1 мс — уже нет.
_DONE_WINDOW_S = 7200

# Бюджет open_sessions по умолчанию (с): таймауты orca и git rev-parse
# вычитаются из одного бюджета; остаток <= 0 — CapError("budget_exhausted").
_BUDGET_S = 3.5


class CapError(Exception):
    """Проверка не удалась: причина — текст (вызывающий решает сам; cap_decision
    превращает её в «неизвестно», не останавливая запуск)."""


def _now_ms() -> float:
    return time.time() * 1000.0


def _updated_ms(value) -> float | None:
    """updatedAt → конечное число; None — мусор. Парсинг один раз (float),
    затем math.isfinite: строки «NaN»/«inf» и прочий мусор не проходят."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def find_orca_cli() -> str:
    """CLI Orca: сначала то, что находит hw_peers._find_orca_cli
    (ORCA_CLI_COMMAND-файл, ~/.config/orca/cli/bin/orca,
    ~/.local/bin/orca-ide, затем which), затем shutil.which по именам orca,
    orca-ide, orca-dev. Пусто — Orca недоступна."""
    if hw_peers is not None:
        found = hw_peers._find_orca_cli()
        if found:
            return found
    for name in _CLI_WHICH_ORDER:
        found = shutil.which(name)
        if found:
            return found
    return ""


def self_orca_id() -> str:
    """Свой orca id сессии (ORCA_SESSION_ID, затем ORCA_AGENT_SESSION_ID) —
    для cap_decision; пусто — сессия вне Orca."""
    return hw_peers._self_orca_id(os.environ) if hw_peers is not None else ""


def _snapshot_agents(snapshot: object) -> tuple[list, bool]:
    """(список агентов, truncated) из ответа agent list; мусор — CapError."""
    result = snapshot.get("result") if isinstance(snapshot, dict) else None
    agents = result.get("agents") if isinstance(result, dict) else None
    if not isinstance(agents, list):
        raise CapError("orca_error")
    truncated = bool(result.get("truncated")) if isinstance(result, dict) else False
    return agents, truncated


def read_snapshot(cli: str = "", timeout_s: float | None = None) -> object:
    """Одно чтение `orca agent list --json`: разобранный ответ Orca (словарь
    с result.agents/truncated) — общий снимок для open_sessions(snapshot=)
    и hw_peers.send_preflight(agents=...): квитанция кода 3 horcachat
    строится по одному чтению списка, без вызова agent list на каждого
    адресата. Пустой cli — прежний поиск find_orca_cli. CapError — те же
    причины, что open_sessions (нет CLI, rc, таймаут, мусор от orca)."""
    if hw_peers is None:
        raise CapError("hw_peers_unavailable")
    cli = cli or find_orca_cli()
    if not cli:
        raise CapError("orca_cli_unavailable")
    if timeout_s is None:
        timeout_s = hw_peers.ORCA_TIMEOUT_S
    try:
        res = subprocess.run([cli, "agent", "list", "--json"],
                             capture_output=True, text=True, timeout=timeout_s)
        if res.returncode != 0:
            raise CapError(f"orca_rc_{res.returncode}")
        return json.loads(res.stdout)
    except subprocess.TimeoutExpired:
        raise CapError("orca_timeout") from None
    except (OSError, ValueError) as exc:
        raise CapError(f"orca_error_{type(exc).__name__}") from None


def _worktree_show_path(selector: str, cli: str, timeout_s: float) -> str | None:
    """Путь селектора из `orca worktree show --worktree <sel> --json`
    (result.worktree.path); None — не разрешён (ошибка, не найден).
    Нет времени или таймаут — CapError: кандидата не удалось проверить,
    список недостоверен (круг 8)."""
    if timeout_s <= 0:
        raise CapError("budget_exhausted")
    try:
        res = subprocess.run(
            [cli, "worktree", "show", "--worktree", selector, "--json"],
            capture_output=True, text=True, timeout=timeout_s,
        )
        payload = json.loads(res.stdout) if res.returncode == 0 else None
    except subprocess.TimeoutExpired as exc:
        raise CapError("record_timeout") from exc
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    result = payload.get("result") if isinstance(payload, dict) else None
    worktree = result.get("worktree") if isinstance(result, dict) else None
    if (isinstance(payload, dict) and payload.get("ok")
            and isinstance(worktree, dict) and isinstance(worktree.get("path"), str)
            and worktree["path"]):
        return worktree["path"]
    return None


def _resolve_worktree_path(worktree_id: str, deadline: float, cli: str,
                           folder_cache: dict[str, str]) -> str:
    """Путь из worktreeId записи: `repo::/path` — часть после `::`;
    `folder:<id>` — через orca worktree show (общий бюджет, кэш); прочее —
    как есть. Пусто — пути нет (запись пропускается)."""
    if "::" in worktree_id:
        return worktree_id.split("::", 1)[1]
    if worktree_id.startswith("folder:"):
        if worktree_id not in folder_cache:
            folder_cache[worktree_id] = _worktree_show_path(
                worktree_id, cli, deadline - time.monotonic()) or ""
        return folder_cache[worktree_id]
    return worktree_id


_NOT_A_REPO = "fatal: not a git repository (or any of the parent directories): .git"
_NOT_A_REPO_BOUNDARY_PREFIX = "fatal: not a git repository (or any parent up to mount point "
_NOT_A_REPO_BOUNDARY_LINE2 = "Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set)."


def _is_not_a_git_repo(stderr_text: str) -> bool:
    """Точное доказательство git, что путь не внутри репозитория: либо однострочный
    ответ до корня ФС, либо двухстрочный ответ при остановке на границе монтирования
    (например, отдельный tmpfs на /tmp). Ровно один необязательный завершающий LF,
    без лишних пустых строк и прочих разделителей строк (VT/FF/CR/U+2028)."""
    if any(ch in stderr_text for ch in ("\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\x00")):
        return False
    body = stderr_text[:-1] if stderr_text.endswith("\n") else stderr_text
    if body == _NOT_A_REPO:
        return True
    lines = body.split("\n")
    if (
        len(lines) == 2
        and lines[0].startswith(_NOT_A_REPO_BOUNDARY_PREFIX)
        and lines[0].endswith(")")
        and lines[1] == _NOT_A_REPO_BOUNDARY_LINE2
    ):
        mount = lines[0][len(_NOT_A_REPO_BOUNDARY_PREFIX):-1]
        return mount.startswith("/")
    return False


def _candidate_common_dir(path: str, timeout_s: float) -> str:
    """git common dir каталога кандидата. Пусто — только при доказательстве,
    что кандидат в другом месте: каталога нет, или git ответил «not a git
    repository». Любой другой исход (таймаут, отказ в доступе, прочая
    ошибка) — CapError("record_unchecked"): кандидат не проверен, список
    неполный (круг 9). Доказательства (круг 10): lstat — именно
    FileNotFoundError (EACCES и прочее — не проверен); git — точный
    ответ _is_not_a_git_repo (путь в тексте других ошибок не принимается
    за диагноз)."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return ""  # рабочего дерева сессии больше нет
    except (OSError, ValueError) as exc:
        raise CapError("record_unchecked") from exc
    try:
        res = subprocess.run(
            ["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, timeout=timeout_s,
            # без унаследованных GIT_* и байт в байт — как hw_peers._git_common_dir, с которым
            # сравнивается target_common: иначе GIT_DIR или «shop.git » давали ложное «свободно»
            env={**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                 "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CapError("record_unchecked") from exc
    try:  # разбор ответа: любая ошибка — запись не проверена, не «свободно»
        out = res.stdout[:-1] if res.stdout.endswith(b"\n") else res.stdout
        if res.returncode == 0 and out:
            return str(Path(os.fsdecode(out)).resolve())
        not_a_repo = _is_not_a_git_repo(res.stderr.decode("utf-8", "replace"))
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
        raise CapError("record_unchecked") from exc
    if res.returncode == 128 and not_a_repo:
        return ""
    raise CapError("record_unchecked")


def _busy_record(agent: object, family: str, target_common: str, now_ms: float,
                 deadline: float, cli: str, common_cache: dict[str, str],
                 folder_cache: dict[str, str]) -> dict | None:
    """Запись занятой сессии семейства family в target_common; None — не
    занимает (не то семейство/состояние, другой репозиторий, битые данные).
    Любое исключение — битая запись: вызывающий пропускает только её.
    CapError (бюджет) пробрасывается — список недостоверен целиком."""
    if not isinstance(agent, dict):
        return None
    if FAMILY_BY_ID.get(str(agent.get("agent") or "")) != family:
        return None
    if agent.get("hostId", "local") != "local":
        return None
    state = str(agent.get("state") or "")
    updated = _updated_ms(agent.get("updatedAt"))
    if updated is None:
        return None  # updatedAt NaN/inf/мусор — запись недостоверна
    if state == "working":
        pass  # working занимает место всегда, сколько бы ни прошло
    elif state == "done":
        if updated <= 0 or (now_ms - updated) > _DONE_WINDOW_S * 1000.0:
            return None  # старая или битая done: место свободно
    else:
        return None
    worktree_id = str(agent.get("worktreeId") or "")
    wt_path = _resolve_worktree_path(worktree_id, deadline, cli, folder_cache)
    if not wt_path:
        return None  # нет пути (folder: не разрешён и т.п.)
    if wt_path not in common_cache:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CapError("budget_exhausted")
        common_cache[wt_path] = _candidate_common_dir(
            wt_path, min(hw_peers.GIT_TIMEOUT_S, remaining))
    if not common_cache[wt_path] or common_cache[wt_path] != target_common:
        return None
    return {
        "orca_id": str(agent.get("orcaSessionId") or ""),  # "" — занимает, адреса нет
        "state": state,
        "kind": str(agent.get("kind") or ""),
        "updated": updated,
    }


def open_sessions(family: str, repo_path: str,
                  budget: float = _BUDGET_S, *,
                  cli: str = "", snapshot: object = None) -> tuple[list[dict], str | None]:
    """Занятые сессии семейства family в репозитории repo_path (один git
    common dir, все его worktree вместе): (список записей, предупреждение|None).

    cli/snapshot передаются параметром (horcachat выбирает CLI один раз и
    читает список один раз): пустой cli — прежний поиск find_orca_cli;
    snapshot (ответ read_snapshot) — agent list не читается заново.

    Запись: {"orca_id", "state", "kind", "updated"}; порядок — working первым,
    затем самая свежая done. Занятые: working — всегда (и без orcaSessionId);
    done — пока updatedAt не старше 7200 с (ровно 7200 с — занимает, 7200 с +
    1 мс — нет). worktreeId folder:<id> — путь через orca worktree show;
    ошибка одной записи (любое исключение) — пропуск только этой записи.
    Ответ agent list с truncated:true без совпадений — предупреждение
    «снимок неполный»: пустому списку верить нельзя.

    Бюджет исчерпан среди сканирования, но совпадение уже найдено — НЕ
    исключение: (записи, "budget_exhausted") — busy со списком, помеченным
    неполным; без совпадений — исключение, как раньше.

    Ошибка всего списка (hw_peers недоступны, repo_path не репозиторий, CLI
    не найден, таймаут/код/мусор от orca, кончившийся бюджет без совпадений)
    — CapError (причина); вызывающий решает сам (cap_decision — «неизвестно»,
    fail-open).
    """
    if hw_peers is None:
        raise CapError("hw_peers_unavailable")
    if not family:
        raise CapError("no_family")
    cli = cli or find_orca_cli()
    if not cli:
        raise CapError("orca_cli_unavailable")
    deadline = time.monotonic() + budget
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CapError("budget_exhausted")
    target_common = hw_peers._git_common_dir(
        repo_path, min(hw_peers.GIT_TIMEOUT_S, remaining))
    if not target_common:
        raise CapError("no_common_dir")
    if snapshot is None:  # снимок передан — agent list не читается заново
        snapshot = read_snapshot(cli, min(hw_peers.ORCA_TIMEOUT_S, remaining))
    agents, truncated = _snapshot_agents(snapshot)

    now_ms = _now_ms()
    records: list[dict] = []
    common_cache: dict[str, str] = {}
    folder_cache: dict[str, str] = {}
    try:
        for agent in agents:
            if deadline - time.monotonic() <= 0:
                raise CapError("budget_exhausted")
            try:
                record = _busy_record(agent, family, target_common, now_ms,
                                      deadline, cli, common_cache, folder_cache)
            except CapError:
                raise  # бюджет: список недостоверен целиком, это не «битая запись»
            except Exception:
                continue  # битая запись: пропуск только её, остальные считаются
            if record is not None:
                records.append(record)
    except CapError as exc:
        if not records:
            raise  # совпадений нет — неизвестно, как раньше
        records.sort(key=lambda r: (r["state"] != "working", -r["updated"], r["orca_id"]))
        return records, str(exc) or "budget_exhausted"  # совпадение найдено: busy, список неполный
    if records:
        records.sort(key=lambda r: (r["state"] != "working", -r["updated"], r["orca_id"]))
        # неполный снимок: busy, но «только я» не утверждается
        return records, "orca_snapshot_truncated" if truncated else None
    if truncated:
        return [], "orca_snapshot_truncated"  # совпадений нет, но снимок неполный
    return [], None


def _repo_name(repo_path: str) -> str:
    """Имя репозитория для сообщений: корень git от repo_path; '?' — без git."""
    if hw_peers is None:
        return "?"
    common = hw_peers._git_common_dir(repo_path)
    if not common:
        return "?"
    return Path(hw_peers._repo_root_from_common(common)).name


def cap_decision(family: str, repo_path: str, self_orca_id: str = "",
                 budget: float = _BUDGET_S, *,
                 cli: str = "", snapshot: object = None) -> dict:
    """Решение для запуска нового оркестратора семейства family в репозитории
    repo_path:

    - {"decision": "free"} — место свободно;
    - {"decision": "busy", "recipients": [записи open_sessions], "only_me":
      bool, "repo": имя репозитория} — занято; только_я — единственная
      занятая сама вызывающая сессия self_orca_id («оркестратор здесь ты
      сам»); при неполном списке (предупреждение open_sessions: бюджет
      кончился среди сканирования) только_я не утверждается; адресаты для
      передачи проверяет hw_peers.send_preflight;
    - {"decision": "unknown", "reason": str} — проверка не удалась (fail-open,
      запуск не блокировать; причина — одна строка предупреждения).

    cli/snapshot передаются в open_sessions (см. там).
    """
    if not family:
        return {"decision": "free"}
    try:
        records, warning = open_sessions(family, repo_path, budget, cli=cli, snapshot=snapshot)
    except CapError as exc:
        return {"decision": "unknown", "reason": str(exc)}
    except Exception as exc:  # непредвиденное — тоже «неизвестно», не авария
        return {"decision": "unknown", "reason": f"{type(exc).__name__}: {exc}"}
    if records:
        return {
            "decision": "busy",
            "recipients": records,
            "only_me": not warning and bool(self_orca_id) and len(records) == 1
                       and records[0]["orca_id"] == self_orca_id,
            "repo": _repo_name(repo_path),
        }
    if warning:
        return {"decision": "unknown", "reason": warning}
    return {"decision": "free"}
