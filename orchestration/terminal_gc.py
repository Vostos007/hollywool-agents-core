#!/usr/bin/env python3
"""Orca terminal GC: reap detached terminal process trees, optionally close
provably idle lanes.

Read-only by default. `--apply` reaps orphans; `--apply --close-idle` also
closes registered lanes that showed zero CPU progress for the whole grace
window. Nothing carrying a keep marker is ever touched.

Companion to scripts/terminal_hygiene.py, which only reports (it must not
close: a close-by-list killed a working lane on 2026-08-08). This script closes
only what it can prove is detached from a live PTY, plus an explicit opt-in
idle rule. Marker vocabulary: docs/kb/ORCA_TERMINAL_GC.md.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

# Реестра полос и проверки незапушенной работы полосы больше нет (28.10.2026, полосы сняты):
# gc судит по прежним признакам панели и дерева, как делал при одиночной копии без соседей.
lane_state = None
lane_relay = None

ORCA = os.environ.get("ORCA_CLI", "orca")
CONFIG_DIR = Path(os.environ.get("ORCA_GC_DIR", Path.home() / ".config/orca/gc"))
KEEP_FILE = CONFIG_DIR / "keep.txt"
STATE_FILE = CONFIG_DIR / "state.json"
ADDRESS_FILE = CONFIG_DIR / "address_book.json"
LOG_FILE = CONFIG_DIR / "actions.jsonl"
OPENCODE_DB = Path.home() / ".local/share/opencode/opencode.db"

KEEP_TAGS = ("#keep", "#busy", "#hold", "#no-gc", "[keep]", "[hold]", "orca-gc:keep")
KEEP_WORKSPACE_STATUS = ("in-review",)
CPU_ACTIVE_SECONDS = 0.5
# Рост CPU защищает сироту только пока она моложе этого потолка: старше —
# зависший хвост закрытой панели, а не работа (замер 12.09,
# docs/kb/ORCA_ORPHAN_TREE_20260912.md: панель 45 минут держала 29 процессов).
ORPHAN_ACTIVE_MAX_MIN = 30
NOTIFY_REPEAT_SECONDS = 3600
# Стук называет команду уборки: полос и `lane gc` больше нет (28.10.2026).
NOTIFY_TEXT = "orca-gc: осиротевших окон {n}, памяти {mb} МБ. Убрать: python3 orchestration/terminal_gc.py --apply"
NOTIFY_LANE_TEXT = ("orca-gc: полоса {lane}, дерево {tree}, панель {handle}: "
                    "агент вышел, работа могла остаться несданной")
NOTIFY_UNOWNED_TEXT = "владелец панели не записан"
# Панель без агента, молчащая дольше этого, держит память ни за что.
FINISHED_LANE_SILENT_MIN = 30
CLK = os.sysconf("SC_CLK_TCK")

# Наряд unit 4: стадии старта полосы из durable реестра. Панель такой полосы не
# считается ни сиротой, ни закончившейся: владение уже доказано записью, стук и
# уборка — решение владельца, а не таймера.
LANE_STARTING_STAGES = ("provisional", "dispatched", "recovery")
# Молчание панели не конец задачи. Конец пишет полоса сама.
LANE_ENDED_STAGES = frozenset({"closed", "done", "succeeded", "abandoned", "failed", "handed-off"})

# Наряд mem-reaper п.3: пустые группы lane-* старше этого — rmdir (в service
# копилось ~130 пустых каталогов после каждой полосы).
EMPTY_LANE_GROUP_MIN = 10
# Наряд mem-reaper п.6: bfs/find с корнем / старше этого — убить по PID.
ROOT_SCAN_MAX_MIN = 15
CGROUP_SERVICE = Path(
    os.environ.get("GC_CGROUP_SERVICE", "/sys/fs/cgroup/system.slice/orca-worker.service")
)

# Видимость панелей (владелец 21.09): агент живёт в видимой вкладке полос.
# Панель с агентным заголовком вне раскладки — нарушение, а не «сирота».
AGENT_TITLE_MARKERS = ("OC |", "π -", "grok", "agy", "codex")
VIOLATION_REASON = "НАРУШЕНИЕ: панель вне вкладки полос"


def lane_stage_by_path(paths) -> dict[str, str]:
    """stage полосы по реальному пути дерева: durable реестр, только чтение.

    Реестр проекта разрешается по самому дереву (lane_state.project_id читает
    общий .git без подпроцесса), поэтому gc не обязан знать репозиторий.
    lane_state недоступен (одиночная копия без соседа) или реестр молчит —
    значения нет: gc судит по прежним признакам, не выдумывая стадию.
    """
    out: dict[str, str] = {}
    if lane_state is None:
        return out
    for raw in paths:
        try:
            real = os.path.realpath(str(raw))
        except (TypeError, ValueError):
            continue
        if not real or real in out or not os.path.isdir(real):
            continue
        stage = ""
        try:
            data = lane_state.peek_registry(real)
        except Exception:  # noqa: BLE001 — gc не наблюдает полосу, а не падает
            continue
        for entry in (data.get("lanes") or {}).values():
            if not isinstance(entry, dict) or not entry.get("dir"):
                continue
            if os.path.realpath(str(entry["dir"])) == real:
                stage = entry.get("stage") or "running"
                break
        out[real] = stage
    return out


def handle_lane_stages(terminals: dict[str, dict], procs: dict, worktrees: list[dict]) -> dict[str, str]:
    """handle → stage полосы: путь дерева панели (или осиротевшего процесса)
    ищется в durable реестре своего проекта."""
    wt_by_id = {w.get("worktreeId"): w for w in worktrees}

    def _path_of(term, wt_id=""):
        path = (term or {}).get("worktreePath")
        if not path and wt_id:
            path = (wt_by_id.get(wt_id) or {}).get("path")
        return path

    paths = set()
    for term in terminals.values():
        path = _path_of(term, (term or {}).get("worktreeId"))
        if path:
            paths.add(path)
    for handle, hp in procs.items():
        if handle in terminals or not getattr(hp, "worktree_id", ""):
            continue
        path = (wt_by_id.get(hp.worktree_id) or {}).get("path")
        if path:
            paths.add(path)
    by_real = lane_stage_by_path(paths)
    out: dict[str, str] = {}
    for handle, term in terminals.items():
        path = _path_of(term, (term or {}).get("worktreeId"))
        stage = by_real.get(os.path.realpath(str(path))) if path else ""
        if stage:
            out[handle] = stage
    for handle, hp in procs.items():
        if handle in out or handle in terminals or not getattr(hp, "worktree_id", ""):
            continue
        path = (wt_by_id.get(hp.worktree_id) or {}).get("path")
        stage = by_real.get(os.path.realpath(str(path))) if path else ""
        if stage:
            out[handle] = stage
    return out


def registered_lane_panels() -> tuple[set[str], set[str], dict[str, str]]:
    """(ручки worker/reviewer, tab_id вкладок, ручка → дерево полосы) из реестров ВСЕХ проектов.

    Реестр один на проект, панели полос живут в чекауте координатора другого
    проекта. Живой дефект 21.09 ~14:55: чужой `lane gc --apply` закрыл панели
    проверяющих двух полос; якорное чтение (по путям, которые gc видит сам)
    оставляло полосу чужого проекта невидимой. Поэтому реестры берутся
    перечислением всего state root (один каталог на проект): ручка, записанная
    ЛЮБЫМ проектом, закрыта быть не может (владелец 21.09).

    Наряд A-panel, A2: нечитаемый корень state или БИТЫЙ реестр — не «пусто»,
    а неполные доказательства: исключение поднимается, вызывающий отключает
    разрушительные действия. Битый реестр, прочитанный как пустой, снимал
    защиту с ручек, записанных в нём.
    """
    handles: set[str] = set()
    tabs: set[str] = set()
    dirs: dict[str, str] = {}
    if lane_state is None:
        return handles, tabs, dirs
    try:
        roots = {lane_state.state_root()}
        # GC protects handles across every known project-state root. In
        # particular, an explicit isolated LANE_STATE_HOME must not hide the
        # normal XDG registry used by another coordinator.
        xdg = os.environ.get("XDG_STATE_HOME")
        if xdg:
            roots.add(Path(xdg).expanduser() / lane_state.STATE_DIR_NAME)
        files = sorted({file for root in roots
                        for file in root.glob(f"*/{lane_state.REGISTRY_NAME}")})
    except Exception as exc:  # state root не читается: доказательств нет
        raise RuntimeError(f"корень state не читается: {str(exc)[:120]}") from exc
    for file in files:
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"реестр не прочитан: {file} ({str(exc)[:120]})") from exc
        if not isinstance(data, dict):
            raise TypeError(f"реестр не прочитан: {file} (не словарь)")
        for entry in (data.get("lanes") or {}).values():
            if not isinstance(entry, dict):
                continue
            tree = str(entry.get("dir") or "")
            for key in ("worker_handle", "reviewer_handle"):
                value = entry.get(key)
                if isinstance(value, str) and value.startswith("term_"):
                    handles.add(value)
                    if tree:
                        dirs.setdefault(value, tree)
            tab = entry.get("tab_id")
            if isinstance(tab, str) and tab:
                tabs.add(tab)
    return handles, tabs, dirs


def _panes(node):
    if isinstance(node, dict):
        handle = node.get("handle")
        if isinstance(handle, str) and handle.startswith("term_"):
            yield handle
        for value in node.values():
            yield from _panes(value)
    elif isinstance(node, list):
        for value in node:
            yield from _panes(value)


def _layout_tabs(layout):
    if isinstance(layout, dict):
        if isinstance(layout.get("tabs"), list):
            yield from layout["tabs"]
        for value in layout.values():
            yield from _layout_tabs(value)
    elif isinstance(layout, list):
        for value in layout:
            yield from _layout_tabs(value)


def _valid_pane_node(node) -> str | None:
    if not isinstance(node, dict):
        return "visualLayouts содержит некорректный узел panes"
    ntype = node.get("type")
    if ntype == "pane-split":
        if "first" not in node or "second" not in node:
            return "visualLayouts содержит неполный pane-split"
        return _valid_pane_node(node["first"]) or _valid_pane_node(node["second"])
    if ntype == "terminal":
        handle = node.get("handle")
        if not isinstance(handle, str) or not handle.startswith("term_"):
            return "visualLayouts содержит terminal без корректного handle"
        return None
    if ntype is None:
        handle = node.get("handle")
        if isinstance(handle, str) and handle.startswith("term_"):
            return None
        if "children" in node:
            children = node["children"]
            if not isinstance(children, list) or not children:
                return "visualLayouts содержит некорректные children"
            for child in children:
                bad = _valid_pane_node(child)
                if bad:
                    return bad
            return None
    return "visualLayouts содержит некорректный узел panes"


def _valid_layout_node(node) -> tuple[str | None, bool]:
    if not isinstance(node, dict):
        return "visualLayouts содержит некорректный узел раскладки", False
    ntype = node.get("type")
    if ntype == "split":
        if "first" not in node or "second" not in node:
            return "visualLayouts содержит неполный split", False
        bad1, found1 = _valid_layout_node(node["first"])
        if bad1:
            return bad1, False
        bad2, found2 = _valid_layout_node(node["second"])
        if bad2:
            return bad2, False
        return None, found1 or found2
    if ntype == "group" or (ntype is None and "tabs" in node):
        tabs = node.get("tabs")
        if not isinstance(tabs, list) or not tabs:
            return "visualLayouts содержит некорректные tabs", False
        for tab in tabs:
            if not isinstance(tab, dict):
                return "visualLayouts содержит некорректную вкладку", False
            if "title" in tab and tab["title"] is not None and not isinstance(tab["title"], str):
                return "visualLayouts содержит некорректный title вкладки", False
            if "tabId" in tab and tab["tabId"] is not None and not isinstance(tab["tabId"], str):
                return "visualLayouts содержит некорректный tabId вкладки", False
            if "panes" not in tab:
                return "visualLayouts содержит вкладку без panes", False
            panes = tab["panes"]
            if isinstance(panes, dict):
                bad = _valid_pane_node(panes)
                if bad:
                    return bad, False
            elif isinstance(panes, list):
                if not panes:
                    return "visualLayouts содержит пустой список panes", False
                for item in panes:
                    bad = _valid_pane_node(item)
                    if bad:
                        return bad, False
            else:
                return "visualLayouts содержит некорректные panes", False
        return None, True
    return "visualLayouts содержит некорректный узел раскладки", False


def _invalid_visual_layouts_reason(raw_layouts: list) -> str | None:
    """Отклоняет некорректные записи visualLayouts вместо трактовки их как пустой раскладки."""
    for layout in raw_layouts:
        if not isinstance(layout, dict):
            return "visualLayouts содержит некорректный элемент"
        target = layout["root"] if "root" in layout else layout
        bad, found_tabs = _valid_layout_node(target)
        if bad:
            return bad
        if not found_tabs:
            return "visualLayouts не содержит tabs"
    return None


def load_layout() -> dict:
    # 21.09: без --json orca печатает текст, json.loads падал «Expecting value» —
    # раскладка «не читалась» на каждом прогоне.
    return run_json(["terminal", "list", "--include-visual-layouts", "--json"])


def attached_handles(layout_data: dict, lane_tab_ids: set[str] | None = None) -> set[str]:
    """Ручки панелей, стоящие во вкладках раскладки; вкладки полос — отдельно.

    Вкладка полос: заголовок «Полосы …» ИЛИ tabId из реестра (живая Orca
    теряет заголовки вкладок — наряд 0c этой полосы).
    """
    layouts = (layout_data or {}).get("visualLayouts", []) if isinstance(layout_data, dict) else []
    attached: set[str] = set()
    lane_handles: set[str] = set()
    for layout in layouts:
        for tab in _layout_tabs(layout):
            panes = set(_panes(tab))
            attached |= panes
            raw_title = tab.get("title") if isinstance(tab, dict) else ""
            title = raw_title if isinstance(raw_title, str) else ""
            tab_id = tab.get("tabId") if isinstance(tab, dict) else None
            if title.startswith("Полосы") or (isinstance(tab_id, str) and tab_id in (lane_tab_ids or set())):
                lane_handles |= panes
    return attached, lane_handles


def agent_panel_violations(terminals: dict[str, dict], attached: set[str],
                           registered: set[str], procs: dict,
                           self_wt: str | None = None) -> list[Verdict]:
    """Агентная панель вне раскладки — нарушение, а не «сирота» (владелец 21.09).

    Координаторские панели и голые оболочки не трогаются: заголовок без
    агентных меток не кандидат, панель в раскладке не кандидат, панель
    реестровой полосы (worker_handle/reviewer_handle) защищена записью.

    21.09 (hollywool-ru): `self_wt` задан — судятся только панели СВОЕГО
    рабочего дерева; чужой проект убирает свои панели сам. Один `gc --apply`
    из hollywool-ru закрыл 9 панелей других проектов (3 полосы Shopware).
    """
    out: list[Verdict] = []
    for handle, term in sorted(terminals.items()):
        term = term or {}
        title = (term.get("title") or "").lower()
        if not any(marker.lower() in title for marker in AGENT_TITLE_MARKERS):
            continue
        if handle in attached or handle in registered:
            continue
        if self_wt and term.get("worktreeId") != self_wt:
            continue
        hp = procs.get(handle)
        out.append(Verdict(handle, "reap-violation", VIOLATION_REASON,
                           hp.rss_mb if hp else 0.0))
    return out


def run_json(args: list[str]) -> dict:
    proc = subprocess.run([ORCA, *args], capture_output=True, text=True, timeout=60)
    if proc.returncode:
        raise RuntimeError(f"{' '.join(args)}: {proc.stderr.strip()[:160] or proc.returncode}")
    body = json.loads(proc.stdout)
    if body.get("ok") is False:
        message = (body.get("error") or {}).get("message", "unknown error")
        raise RuntimeError(f"{' '.join(args)}: {message}")
    return body.get("result", {})


def _validate_terminal_items(items: list) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for t in items:
        if not isinstance(t, dict) or not isinstance(t.get("handle"), str) or not t["handle"]:
            raise RuntimeError("terminal list malformed")
        handle = t["handle"]
        if handle in out:
            raise RuntimeError(f"terminal list has duplicate handle {handle!r}")
        out[handle] = t
    return out


def load_terminals() -> dict[str, dict]:
    res = run_json(["terminal", "list", "--json"])
    if res.get("truncated") is True:
        raise RuntimeError("terminal list truncated")
    items = res.get("terminals", [])
    if not isinstance(items, list):
        raise RuntimeError("terminal list malformed")
    if "totalCount" in res and (type(res["totalCount"]) is not int or res["totalCount"] != len(items)):
        raise RuntimeError(f"terminal list incomplete (totalCount={res['totalCount']!r}, got={len(items)})")
    return _validate_terminal_items(items)


def load_worktrees() -> list[dict]:
    return run_json(["worktree", "ps", "--json"]).get("worktrees", [])


def load_workers() -> list[dict]:
    # Fail-closed: if the registry cannot be read we must not guess which
    # supervised lane is live, so the exception propagates and main() exits 2.
    return run_json(["orchestration", "worker-list", "--json"]).get("workers", [])


def keep_file_entries() -> set[str]:
    try:
        lines = KEEP_FILE.read_text().splitlines()
    except OSError:
        return set()
    return {line.strip() for line in lines if line.strip() and not line.strip().startswith("#")}


def keep_reasons(handle, term, wt, workers, env_keep, file_keep, self_handle, self_wt, close_idle,
                 lane_stage=None, lane_panel=False):
    reasons: list[str] = []
    text = " ".join(
        filter(None, [
            (term or {}).get("title", ""),
            (wt or {}).get("displayName", ""),
            (wt or {}).get("comment", ""),
        ])
    ).lower()
    if any(tag in text for tag in KEEP_TAGS):
        reasons.append("tag")
    if lane_panel:
        # Панель реестровой полосы (worker_handle/reviewer_handle): владение
        # доказано записью, gc её не трогает (инцидент 21.09 12:15 — таймер
        # закрыл панель воркера как «сироту» в чекауте координатора).
        reasons.append("lane-panel")
    if (wt or {}).get("isPinned"):
        reasons.append("pinned")
    for key in ("linkedPR", "linkedIssue", "linkedLinearIssue"):
        if (wt or {}).get(key):
            reasons.append(key)
    if (wt or {}).get("workspaceStatus") in KEEP_WORKSPACE_STATUS:
        reasons.append("in-review")
    if handle in env_keep or handle in file_keep:
        reasons.append("listed")
    if (wt or {}).get("displayName") in file_keep:
        reasons.append("listed-name")
    if handle == self_handle:
        reasons.append("self")
    if self_wt and (wt or {}).get("worktreeId") == self_wt:
        reasons.append("self-worktree")
    if lane_stage in LANE_STARTING_STAGES:
        # Наряд unit 4: полоса в подъёме или recovery уже имеет владельца по
        # durable-записи — сиротой и закончившейся она не считается.
        reasons.append(f"lane-{lane_stage}")
    for worker in workers:
        if worker.get("agentTerminalHandle") != handle:
            continue
        settled = worker.get("workerState") in ("succeeded", "failed", "abandoned", "unsupervised")
        if worker.get("terminalState") == "active" or not settled:
            reasons.append("orchestration-active")
    return reasons


@dataclass
class Verdict:
    handle: str
    action: str          # keep | reap-orphan | reap-idle
    reason: str
    rss_mb: float


def cpu_progress(hp: HandleProcs, prev: dict) -> tuple[float, bool]:
    """(sum of per-pid CPU growth over the window, whether new child pids appeared).

    Only pids present in both samples are compared, so a freshly forked child
    cannot masquerade as progress by carrying its whole lifetime of CPU.
    """
    prev_cpu = {int(k): v for k, v in (prev.get("cpu") or {}).items()}
    growth = 0.0
    for pid, cpu in hp.cpu().items():
        if pid in prev_cpu:
            growth += max(0.0, cpu - prev_cpu[pid])
    new_pids = bool(hp.pids() - set(prev_cpu))
    return growth, new_pids


def classify(terms, procs, worktrees, workers, env_keep, file_keep, self_handle, self_wt,
             state, close_idle, grace_min, now, orphan_active_max_min=ORPHAN_ACTIVE_MAX_MIN,
             lane_stages=None, lane_panels=frozenset()):
    wt_by_id = {w.get("worktreeId"): w for w in worktrees}
    grace = grace_min * 60
    verdicts: list[Verdict] = []
    for handle, hp in sorted(procs.items()):
        term = terms.get(handle)
        wt = wt_by_id.get((term or {}).get("worktreeId")) if term else None
        reasons = keep_reasons(handle, term, wt, workers, env_keep, file_keep,
                               self_handle, self_wt, close_idle,
                               lane_stage=(lane_stages or {}).get(handle),
                               lane_panel=handle in lane_panels)
        if reasons:
            verdicts.append(Verdict(handle, "keep", "marker:" + ",".join(reasons), hp.rss_mb))
            continue
        prev = state.get(handle, {})
        growth, new_pids = cpu_progress(hp, prev)
        orphan = term is None or term.get("orphaned")
        if orphan:
            if hp.pty_alive:
                verdicts.append(Verdict(handle, "keep", "orphan-but-pty-alive", hp.rss_mb))
            elif not prev.get("cpu"):
                verdicts.append(Verdict(handle, "keep", "orphan-no-baseline", hp.rss_mb))
            elif growth > CPU_ACTIVE_SECONDS or new_pids:
                if now - hp.oldest_start < orphan_active_max_min * 60:
                    verdicts.append(Verdict(handle, "keep", "orphan-active", hp.rss_mb))
                else:
                    age_min = int((now - hp.oldest_start) / 60)
                    verdicts.append(Verdict(handle, "reap-orphan",
                                            f"active-but-orphaned {age_min}m", hp.rss_mb))
            elif now - hp.oldest_start < grace:
                verdicts.append(Verdict(handle, "keep", "orphan-in-grace", hp.rss_mb))
            else:
                verdicts.append(Verdict(handle, "reap-orphan", "pty-gone", hp.rss_mb))
            continue
        if not close_idle:
            verdicts.append(Verdict(handle, "keep", "registered", hp.rss_mb))
            continue
        agents = (wt or {}).get("agents", [])
        if any(a.get("state") not in ("done", None) for a in agents):
            verdicts.append(Verdict(handle, "keep", "agent-working", hp.rss_mb))
            continue
        if not prev.get("cpu"):
            verdicts.append(Verdict(handle, "keep", "no-baseline", hp.rss_mb))
            continue
        if growth > CPU_ACTIVE_SECONDS or new_pids:
            state.setdefault(handle, {})["idle_since"] = None
            verdicts.append(Verdict(handle, "keep", "cpu-active", hp.rss_mb))
            continue
        rec = state.setdefault(handle, {})
        idle_since = rec.get("idle_since") or now
        rec["idle_since"] = idle_since
        if now - idle_since < grace:
            verdicts.append(Verdict(handle, "keep",
                                    f"idle+{int((now - idle_since) / 60)}m<grace", hp.rss_mb))
        else:
            verdicts.append(Verdict(handle, "reap-idle",
                                    f"idle {int((now - idle_since) / 60)}m", hp.rss_mb))
    return verdicts, wt_by_id


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def orchestrator_handles(terminals: dict[str, dict], worktrees: list[dict],
                         lane_panels: set[str] = frozenset()) -> list[str]:
    """Живые сессии с агентом на главном рабочем дереве: они ведут работу и создают полосы.

    Признак берётся из данных Orca (isMainWorktree, connected, orphaned,
    agentIdentity), не по имени программы: полосу может вести что угодно,
    список имён устаревает. Голая оболочка на главном дереве агента не держит,
    оторванное или отвалившееся окно текст не примет — стук им не идёт.
    Панель полосы (реестровая ручка или вкладка полос) получателем не бывает:
    с 21.09 воркеры живут в чекауте координатора, и стук «владелец не записан»
    уходил каждому воркеру панели (один записался владельцем чужой полосы
    Shopware, другого остановил Jev).
    """
    main_ids = {w.get("worktreeId") for w in worktrees if w.get("isMainWorktree")}
    return sorted(
        h for h, t in terminals.items()
        if h not in lane_panels
        and (t or {}).get("worktreeId") in main_ids
        and (t or {}).get("connected")
        and not (t or {}).get("orphaned")
        and (t or {}).get("agentIdentity")
    )


def should_notify(state: dict, recipient: str, panels: list[str], now: float) -> bool:
    """Повтор стука — только о новом: сжавшийся набор панелей не новость (15.09).

    Отметка хранит пары получатель → список названных панелей. Все панели уже
    названы этому получателю — повтор не раньше чем через час; среди панелей есть
    хоть одна новая для него — стук идёт сразу. Прежний формат
    (`notify = {"orphans": [...]}`) читается как «отметки нет»: первый тик
    после обновления ведёт себя, будто отметки не было, — без исключения и
    без шквала стуков.
    """
    if not panels:
        return False
    mark = state.get("notify") or {}
    marks = mark.get("recipients")
    if not isinstance(marks, dict):
        return True
    saved = marks.get(recipient)
    if not isinstance(saved, list):
        return True
    if set(panels) - set(saved):
        return True
    # Окно повтора — своё у каждого получателя (`ts_by`); чужой поздний стук
    # не откладывает повтор этому. Общий `ts` — запасной для старых отметок.
    ts_by = mark.get("ts_by") if isinstance(mark.get("ts_by"), dict) else {}
    last = ts_by.get(recipient, mark.get("ts") or 0)
    return now - last >= NOTIFY_REPEAT_SECONDS


def _send(handle: str, text: str | None) -> tuple[bool, str]:
    args = [ORCA, "terminal", "send", "--terminal", handle]
    if text is not None:
        args += ["--text", text]
    args.append("--enter")
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)[:160]
    if proc.returncode:
        return False, f"exit {proc.returncode}: {(proc.stderr or '').strip()[:120]}"
    return True, ""


def knock(handle: str, text: str) -> tuple[bool, str]:
    ok, error = _send(handle, text)
    if not ok:
        return False, error
    # Одна отправка с --enter может оставить текст в поле ввода, поэтому за
    # текстом всегда идёт второй, пустой Enter. Если текст не дошёл, гонять
    # пустой Enter незачем.
    return _send(handle, None)


def finished_lanes(terminals: dict[str, dict], worktrees: list[dict],
                   silent_min: int = FINISHED_LANE_SILENT_MIN,
                   now: float | None = None,
                   lane_stages: dict[str, str] | None = None) -> list[str]:
    """Панели полос, где агент вышел и осталась голая оболочка.

    Признак берётся из данных Orca: у панели с агентом поле agentIdentity
    заполнено, у голой оболочки пусто. Такая панель НЕ убирается: в дереве
    может лежать несданная работа, и решает человек. Наряд unit 4: полоса в
    подъёме или recovery уже объяснена durable-записью — стука «агент вышел»
    о ней не будет.
    """
    now = time.time() if now is None else now
    main_ids = {w.get("worktreeId") for w in worktrees if w.get("isMainWorktree")}
    lane_ids = {w.get("worktreeId") for w in worktrees if not w.get("isMainWorktree")}
    main_paths = {os.path.realpath(w["path"]) for w in worktrees
                  if w.get("isMainWorktree") and w.get("path")}
    out: list[str] = []
    for handle, term in sorted(terminals.items()):
        term = term or {}
        if (lane_stages or {}).get(handle) in LANE_STARTING_STAGES:
            continue
        if term.get("agentIdentity"):
            continue
        # Тишина, даже долгая, не признак конца. Нужна запись полосы о завершении.
        if (lane_stages or {}).get(handle) not in LANE_ENDED_STAGES:
            continue
        # Оторванное окно — дело уборки, а не разговора; окно без связи и окно
        # из дерева, которого Orca не знает, судить не о чем.
        if term.get("orphaned") or not term.get("connected"):
            continue
        if term.get("worktreeId") in main_ids:
            continue
        if term.get("worktreeId") not in lane_ids:
            # Дерево от `git worktree add` (так поднимает каждую полосу lane_start) в
            # `worktree ps` не попадает, хотя `worktree show` его знает (проба 15.09:
            # панель полосы не считалась кончившейся никогда). Судим по каталогу на
            # диске: есть и не главное дерево — полоса; нет — чужое, не судим.
            path = term.get("worktreePath") or ""
            if not path or not os.path.isdir(path) or os.path.realpath(path) in main_paths:
                continue
        out.append(handle)
    return out


def _live_panel(term: dict | None) -> bool:
    return bool((term or {}).get("connected")) and not (term or {}).get("orphaned")


def _same_tree(a, b) -> bool:
    return bool(a) and bool(b) and os.path.realpath(str(a)) == os.path.realpath(str(b))


def resolve_recipients(handle: str, terminals: dict[str, dict], worktrees: list[dict],
                       book: dict, lane_panels: set[str] = frozenset()) -> tuple[list[str], bool]:
    """Кому стучать о панели полосы: адресно, а не всем живым сессиям.

    Цепочка (наряд lane-address-book): книга по дереву полосы → ручка владельца
    жива (есть в terminals, connected, не orphaned и не является панелью полосы)
    — ей; ручка протухла — ровно одна живая панель с тем же деревом и агентом.
    Записи нет, сирота или несколько кандидатов на одном дереве — журнал, без
    отправки. Дерево панели — её worktreePath; у сироты из reap панели нет, и
    вызывающий подкладывает worktreeId из окружения её процесса
    (ORCA_WORKTREE_ID).
    """
    term = terminals.get(handle) or {}
    path = term.get("worktreePath")
    if not path:
        wt = {w.get("worktreeId"): w for w in worktrees}.get(term.get("worktreeId")) or {}
        path = wt.get("path")
    rec = book.get(os.path.realpath(str(path))) if path else None
    rec = rec if isinstance(rec, dict) else {}
    orch = orchestrator_handles(terminals, worktrees, lane_panels)
    if rec:
        owner = rec.get("owner") or ""
        # Наряд A-panel, A5: стук идёт ТОЛЬКО координатору — реестровая ручка
        # worker/reviewer получателем не бывает, даже если книга указала её.
        if owner and owner not in lane_panels and _live_panel(terminals.get(owner)):
            return [owner], True
        found = sorted(
            h for h, t in terminals.items()
            if _live_panel(t)
            and (t or {}).get("agentIdentity")
            and h not in lane_panels
            and _same_tree((t or {}).get("worktreePath"), rec.get("owner_worktree"))
            and (not rec.get("owner_agent")
                 or (t or {}).get("agentIdentity") == rec.get("owner_agent"))
        )
        # Несколько живых панелей на дереве владельца — это уже рассылка. Не слать.
        if len(found) == 1:
            return found, True
        return [], False
    return [], False


def _lane_label(handle: str, terminals: dict[str, dict], worktrees: list[dict],
                book: dict) -> tuple[str, str]:
    """(имя полосы, дерево) для текста стука: из книги, иначе из данных Orca."""
    term = terminals.get(handle) or {}
    wt = {w.get("worktreeId"): w for w in worktrees}.get(term.get("worktreeId")) or {}
    tree = term.get("worktreePath") or wt.get("path") or ""
    rec = book.get(os.path.realpath(str(tree))) if tree else None
    rec = rec if isinstance(rec, dict) else {}
    lane = rec.get("lane") or (wt or {}).get("displayName") or handle
    return lane, tree or "неизвестно"


def notify_orchestrators(handles: list[str], reap: list[Verdict], state: dict,
                          now: float, done: list[str] | None = None,
                          terminals: dict[str, dict] | None = None,
                          worktrees: list[dict] | None = None,
                          book: dict | None = None,
                          orphan_wt: dict[str, str] | None = None,
                          lane_panels: set[str] = frozenset()) -> None:
    """Стук идёт владельцу панели полосы, а не всем живым сессиям (владелец 14.09).

    Каждому получателю — только его панели (адресация resolve_recipients);
    панели без владельца уходят всем оркестраторам с пометкой. Отметка о стуке
    ведётся по получателю: повтор идёт только о новой панели или через час
    (сжавшийся набор — не новость), отметка хранит объединение названных панелей.
    Отметку пишет только попытка доставки: без получателей
    стук уйдёт, как только живая сессия появится, а не через час.
    """
    terms = dict(terminals or {})
    for handle, wt_id in (orphan_wt or {}).items():
        if wt_id and handle not in terms:
            # Сирота из reap без панели: дерево — из окружения её процесса.
            terms[handle] = {"worktreeId": wt_id}
    wts = worktrees or []
    book = book or {}
    orch = list(handles)
    owned: dict[str, list[str]] = {}
    unowned: list[str] = []
    review: list[str] = []
    done_now = set(done or [])
    for handle in [v.handle for v in reap] + list(done or []):
        recipients, targeted = resolve_recipients(handle, terms, wts, book, lane_panels)
        path = (terms.get(handle) or {}).get("worktreePath")
        if not path:
            wt = {w.get("worktreeId"): w for w in wts}.get((terms.get(handle) or {}).get("worktreeId")) or {}
            path = wt.get("path")
        booked = bool(book.get(os.path.realpath(str(path)))) if path else False
        # Без живого владельца не писать никому: ни полосу, ни сироту.
        if not (booked and targeted):
            review.append(handle)
            continue
        for r in recipients:
            owned.setdefault(r, []).append(handle)
    recipients_all = sorted(set(owned))
    if not recipients_all and not review:
        return
    # Отметка читается, решается и пишется под замком на notify.lock: два
    # одновременных запуска читают state.json до чужой записи и стучат оба
    # (15.09: четыре раунда стука за 31 секунду). Замок — только вокруг
    # участка стука, не вокруг уборки. Ошибка взятия замка — стук
    # пропускается с одной строкой в stdout, не исключение.
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        lock_fh = (CONFIG_DIR / "notify.lock").open("a")
    except OSError as exc:
        print(f"Стук пропущен: замок не взят ({str(exc)[:120]}).")
        return
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
        except OSError as exc:
            print(f"Стук пропущен: замок не взят ({str(exc)[:120]}).")
            return
        # Память процесса могла протухнуть ещё до замка: отметку, по которой
        # решается повтор, перечитываем из файла уже под замком.
        fresh = load_state()
        prev = fresh.get("notify") if isinstance(fresh.get("notify"), dict) else {}
        marks = prev.get("recipients") if isinstance(prev.get("recipients"), dict) else {}
        ts_by = prev.get("ts_by") if isinstance(prev.get("ts_by"), dict) else {}
        attempted: dict[str, list[str]] = {}
        done_set = set(done or [])
        if review and should_notify(fresh, "_journal", sorted(review), now):
            for handle in review:
                lane, tree = _lane_label(handle, terms, wts, book)
                note = "для проверки" if handle in done_set else "сирота"
                log_action({"ts": now, "handle": handle, "action": "journal", "note": note, "lane": lane, "tree": tree})
            saved = marks.get("_journal")
            attempted["_journal"] = sorted(set(saved if isinstance(saved, list) else []) | set(review))
        for r in recipients_all:
            panels = sorted(set(owned.get(r, [])))
            if not should_notify(fresh, r, panels, now):
                continue
            parts = []
            reaps_r = [v for v in reap if v.handle in panels]
            if reaps_r:
                parts.append(NOTIFY_TEXT.format(n=len(reaps_r),
                                                mb=round(sum(v.rss_mb for v in reaps_r))))
            for handle in panels:
                if handle in done_set:
                    lane, tree = _lane_label(handle, terms, wts, book)
                    parts.append(NOTIFY_LANE_TEXT.format(lane=lane, tree=tree, handle=handle))
            if not parts:
                continue
            ok, error = knock(r, " ".join(parts))
            record: dict = {"ts": now, "handle": r, "action": "notify", "ok": ok}
            if error:
                record["error"] = error
            log_action(record)
            # Отметка хранит объединение прежних и новых панелей: вернувшаяся
            # панель не становится «новой» повторно.
            saved = marks.get(r)
            attempted[r] = sorted(set(saved if isinstance(saved, list) else []) | set(panels))
        if attempted:
            state["notify"] = {"recipients": {**marks, **attempted}, "ts": now,
                               "ts_by": {**ts_by, **{r: now for r in attempted}}}
            fresh["notify"] = state["notify"]
            save_state(fresh)
    finally:
        lock_fh.close()


def save_state(state: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(STATE_FILE)


# --- адресная книга полос: кто поднял панель, тому и стук (владелец 14.09) ---

def load_book() -> dict:
    """Книга целиком; битый или отсутствующий файл — пустая книга, не исключение."""
    try:
        data = json.loads(ADDRESS_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _is_worktree(directory) -> bool:
    proc = subprocess.run(
        ("git", "-C", str(directory), "rev-parse", "--is-inside-work-tree"),
        capture_output=True, text=True, check=False,
    )
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def _coordinator_of_lane(lane_dir) -> str:
    """Реестровый координатор полосы этого дерева; пусто — записи/координатора нет."""
    if lane_state is None:
        return ""
    try:
        data = lane_state.peek_registry(lane_dir)
    except Exception:  # noqa: BLE001 — реестр молчит: запись не найдена
        return ""
    real = os.path.realpath(str(lane_dir))
    for entry in (data.get("lanes") or {}).values():
        if isinstance(entry, dict) and os.path.realpath(str(entry.get("dir") or "")) == real:
            return str(entry.get("coordinator") or "")
    return ""


def _owner_change_allowed(caller: str, lane_dir) -> tuple[bool, str]:
    """Владельцем полосы становится только доказанный координатор (наряд A-panel, A5).

    Вызывающий с ручкой: она обязана равняться реестровому ``coordinator``
    полосы; у полосы координатора нет — вызывающий не должен быть
    worker/reviewer ни ОДНОЙ полосы (панель исполнителя усыновляет чужую
    полосу — инцидент 21.09). Ручки нет (headless-запуск без ORCA_TERMINAL_HANDLE,
    включая тесты conftest) — вызывающего доказать нельзя, действует прежний
    порядок: отказ возможен только там, где есть кого сверять.
    """
    if not caller:
        return True, ""
    coordinator = _coordinator_of_lane(lane_dir)
    if coordinator:
        if caller == coordinator:
            return True, ""
        return False, (
            f"полоса принадлежит другому координатору ({coordinator}); "
            f"вызывающий {caller} владельцем не записывается"
        )
    registered, _tabs, _dirs = registered_lane_panels()
    if caller in registered:
        return False, (
            f"полоса принадлежит другому координатору: {caller} — панель исполнителя "
            "или проверяющего чужой полосы владельцем не записывается"
        )
    return True, ""


def record_owner(lane_dir, lane: str, owner: str, owner_worktree: str = "",
                 owner_agent: str = "", ts: float | None = None) -> None:
    """Записать владельца полосы: ключ — нормализованный путь дерева полосы.

    Одна книга на машину (не по репозиторию): уборщик ходит по таймеру из дерева
    main-tools и state/lanes.json чужих репозиториев не видит. Ручка панели
    протухает после рестарта orca-worker, поэтому запись хранит ещё путь главного
    дерева владельца и его агента — по ним владелец ищется заново. Запись
    атомарна (tmp + replace, как save_state).

    Каталог без проверки не принимается (дефект 16.09, полоса pos-preferred
    BITRIX): книга взяла ключ с удвоенным хвостом (путь дерева плюс имя полосы),
    lookup_owner по настоящему пути не нашёл ничего, и стук ушёл всем как
    безхозный при живом координаторе. Отказ — исключение с текстом.

    Наряд A-panel, A5: смена владельца принимается только от доказанного
    координатора (_owner_change_allowed); отказ — исключение с названной причиной.
    """
    directory = Path(lane_dir)
    if not directory.is_dir():
        raise ValueError(f"каталога полосы нет на диске: {directory}")
    if not _is_worktree(directory):
        raise ValueError(f"не рабочее дерево git: {directory}")
    allowed, why = _owner_change_allowed(
        os.environ.get("ORCA_TERMINAL_HANDLE", ""), directory)
    if not allowed:
        raise ValueError(why)
    book = load_book()
    book[os.path.realpath(str(directory))] = {
        "lane": lane,
        "owner": owner,
        "owner_worktree": os.path.realpath(str(owner_worktree)) if owner_worktree else "",
        "owner_agent": owner_agent,
        "ts": time.time() if ts is None else ts,
    }
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = ADDRESS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(book, indent=2, sort_keys=True, ensure_ascii=False))
    tmp.replace(ADDRESS_FILE)


def lookup_owner(path) -> dict:
    """Запись владельца по пути дерева; пустой словарь, если записи нет."""
    rec = load_book().get(os.path.realpath(str(path)))
    return rec if isinstance(rec, dict) else {}


def log_action(record: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def memory_line(meminfo_path: Path = Path("/proc/meminfo"), tmp: str = "/tmp") -> str:
    """Строка памяти для отчёта сторожа: доступно, swap занят, /tmp занят.

    Те же числа, что отказали полосу 15.09 (доступно 10 ГБ при пустом swap),
    держатся перед глазами в каждом отчёте. Один десятичный знак у ГБ
    (кБ meminfo → МБ делением на 1000, байты → ГБ на 1000³), проценты целые.
    Нет /proc/meminfo (не Linux) — «нет данных».
    """
    try:
        text = meminfo_path.read_text(encoding="utf-8")
    except OSError:
        return "память: нет данных"
    fields: dict[str, int] = {}
    for line in text.splitlines():
        name, sep, rest = line.partition(":")
        if not sep:
            continue
        try:
            fields[name.strip()] = int(rest.strip().split()[0])
        except (IndexError, ValueError):
            continue
    available_gb = fields.get("MemAvailable", 0) / 1000 / 1000
    swap_total = fields.get("SwapTotal", 0)
    swap_used_pct = (
        round(100 - fields.get("SwapFree", 0) * 100 / swap_total) if swap_total > 0 else 0
    )
    try:
        st = os.statvfs(tmp)
        tmp_gb = (st.f_blocks - st.f_bfree) * st.f_frsize / 1000 ** 3
    except OSError:
        tmp_gb = 0.0
    return (
        f"память: доступно {available_gb:.1f} ГБ, "
        f"swap занят {swap_used_pct} %, /tmp {tmp_gb:.1f} ГБ"
    )


def render(verdicts: list[Verdict], budget: int, applied: list[Verdict] | None = None) -> str:
    reap = [v for v in verdicts if v.action.startswith("reap")]
    total = len(verdicts)
    freed = sum(v.rss_mb for v in reap)
    lines = [
        memory_line(),
        f"Ручных окон: {total} (бюджет {budget}) · к уборке {len(reap)} · освободится ~{freed:.0f} MB",
    ]
    for v in sorted(verdicts, key=lambda x: (x.action == "keep", -x.rss_mb)):
        mark = {"keep": "·", "reap-orphan": "✂", "reap-idle": "✂",
                "reap-violation": "✂"}.get(v.action, "?")
        lines.append(f"  {mark} {v.handle[:30]:32} {v.rss_mb:8.0f}MB  {v.action:12} {v.reason}")
    if applied:
        lines.append(f"\nПрименено: {len(applied)}.")
    if not reap:
        lines.append("\nНечего убирать.")
    return "\n".join(lines)


def _sid_of(pid: int) -> int:
    stat = _read(f"/proc/{pid}/stat").decode("utf-8", "replace")
    if ")" not in stat:
        return -1
    try:
        return int(stat.rsplit(")", 1)[1].split()[3])
    except (IndexError, ValueError):
        return -1


def kill_procs(pids: set[int], sessions: set[int]) -> list[int]:
    """SIGTERM then SIGKILL every pid in the handle's process sessions.

    Children that scrubbed ORCA_TERMINAL_HANDLE from their environment are still
    caught, because they share the session id. The GC's own session is never a
    target.
    """
    my_session = os.getsid(0)
    my_pid = os.getpid()
    targets = {p for p in pids if p != my_pid}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue
        if _sid_of(pid) in sessions:
            targets.add(pid)
    targets = {p for p in targets if _sid_of(p) != my_session}

    for pid in targets:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    time.sleep(2)
    survivors = [pid for pid in targets if _alive(pid)]
    for pid in survivors:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    time.sleep(0.5)
    return [pid for pid in targets if _alive(pid)]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _survived(pid: int) -> bool:
    """Жив и не зомби (тот мёртв по сути: ждёт wait() от родителя, убивать его поздно). Состояние
    берётся одним чтением /proc: два вопроса подряд дают щель, где процесс успевает умереть."""
    stat = _read(f"/proc/{pid}/stat").decode("utf-8", "replace")
    tail = stat.rsplit(")", 1)[-1].split()
    return bool(tail) and tail[0] not in ("Z", "X", "x")


def kill_by_pids(pids: set[int]) -> list[int]:
    """Убить ровно эти PID (наряд mem-reaper п.6): SIGTERM, упорные — SIGKILL.

    В отличие от kill_procs сессия и дети не собираются: долгий find/bfs —
    один процесс, чужую сессию трогать запрещено (границы наряда).
    """
    my_pid = os.getpid()
    targets = {p for p in pids if p != my_pid and _alive(p)}
    for pid in targets:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    time.sleep(1)
    survivors = [pid for pid in targets if _survived(pid)]
    for pid in survivors:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    time.sleep(0.3)  # ядру пора забрать зомби
    return [pid for pid in survivors if _survived(pid)]


def _proc_argv(pid: int) -> list[str]:
    """Аргументы процесса (argv) из /proc/<pid>/cmdline; пусто — не прочиталось."""
    try:
        raw = _read(f"/proc/{pid}/cmdline")
    except OSError:
        return []
    return [part for part in raw.decode("utf-8", "replace").split("\x00") if part]


def _search_root(comm: str, argv: list[str]) -> str:
    """Корень поиска bfs/find по фактическим аргументам (вердикт attempt 1).

    Синтаксис `find [-HLP] [путь…] [выражение]` и `bfs [флаги…] [путь…]`:
    пути стоят до первого предиката (токена с "-"). Проверяется КАЖДЫЙ путь
    (вердикт attempt 2: `find /tmp /` не сводится к первому): хоть один
    путь "/" — поиск по всему диску, иначе первый путь; путей нет — "".
    """
    args = argv[1:] if argv and argv[0].endswith(comm) else argv
    paths: list[str] = []
    for token in args:
        if token.startswith("-"):
            if token in ("-H", "-L", "-P"):
                continue  # режимы обхода, стоят до путей
            break  # выражение началось — пути кончились
        paths.append(token)
    if not paths:
        return ""
    return "/" if "/" in paths else paths[0]


def root_scan_kills(
    procs: dict[str, HandleProcs], protected: set[str], now: float,
    max_min: int = ROOT_SCAN_MAX_MIN,
) -> list[tuple[str, int, str]]:
    """(handle, pid, причина) bfs/find с корнем поиска / старше max_min минут.

    Живой факт 24.09: bfs / -name … ел 40 % ядра 20+ минут. Корень берётся
    из argv процесса, не из cwd: `find /tmp` из корня не ищет весь диск,
    а `find /` из /tmp — ищет. Процессы полос с ключом «не трогать»
    пропускаются (protected — хендлы с любым keep).
    """
    out: list[tuple[str, int, str]] = []
    for handle, hp in procs.items():
        if handle in protected:
            continue
        for p in hp.procs:
            if p.comm not in ("bfs", "find"):
                continue
            if _search_root(p.comm, _proc_argv(p.pid)) != "/":
                continue
            age_min = (now - p.start) / 60
            if age_min < max_min:
                continue
            out.append((handle, p.pid, f"{p.comm} / {age_min:.0f}м"))
    return out


def reap_empty_lane_groups(
    now: float, min_age_min: int = EMPTY_LANE_GROUP_MIN,
    service_dir: Path | None = None,
) -> list[dict]:
    """Пустые группы lane-* старше min_age_min — кандидаты на rmdir.

    Пустая = cgroup.procs без процессов. Возвращет записи для actions.jsonl;
    rmdir делает вызывающий (main) под --apply.
    """
    root = Path(service_dir if service_dir is not None else CGROUP_SERVICE)
    found: list[dict] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return found
    for group in entries:
        if not group.name.startswith("lane-") or not group.is_dir():
            continue
        try:
            if (group / "cgroup.procs").read_text().strip():
                continue
            age_min = (now - group.stat().st_mtime) / 60
        except OSError:
            continue
        if age_min < min_age_min:
            continue
        found.append({"group": str(group), "age_min": round(age_min)})
    return found


SHELLS = {"bash", "sh", "zsh", "fish", "dash"}


def shell_may_close(*, proven_clean: bool, commands: list[str]) -> bool:
    if not proven_clean:
        return False
    return all(command in SHELLS for command in commands)


def merged_to_main(returncode: int, stdout: str) -> bool:
    """Сдача только когда в origin/main нет чужих коммитов. Своя ветка не считается."""
    return returncode == 0 and stdout.strip() == "0"


def tree_proven_clean(tree: str) -> bool:
    if lane_relay is None or not tree or not os.path.isdir(tree):
        return False
    try:
        note = lane_relay.unpushed_work(Path(tree))
    except Exception:
        return False
    if note:
        return False
    fetched = subprocess.run(
        ["git", "-C", tree, "fetch", "--quiet", "origin", "main"],
        capture_output=True, text=True, timeout=30,
    )
    if fetched.returncode != 0:
        return False
    ahead = subprocess.run(
        ["git", "-C", tree, "rev-list", "--count", "origin/main..HEAD"],
        capture_output=True, text=True, timeout=15,
    )
    if not merged_to_main(ahead.returncode, ahead.stdout):
        return False
    proc = subprocess.run(["git", "-C", tree, "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True, timeout=15)
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def lane_diff(tree: str) -> str:
    """Что ещё не совпало с origin/main и что не закоммичено."""
    if not tree:
        return ""
    parts = []
    for args in (
        ["git", "-C", tree, "diff", "origin/main...HEAD"],
        ["git", "-C", tree, "diff", "HEAD"],
    ):
        proc = subprocess.run(args, capture_output=True, text=True, timeout=20)
        if proc.returncode == 0 and proc.stdout.strip():
            parts.append(proc.stdout)
    return "\n".join(parts)


def jev_blocks_close(diff_text: str, *, screen=None) -> bool:
    """Подозрительный дифф или молчание jev не дают закрыть панель.

    Пустой дифф не отправляем: смотреть нечего, платить не за что.
    """
    text = diff_text.strip()
    if not text:
        return False
    if len(text) > 80_000:
        return True
    fn = screen
    if fn is None:
        from orchestration.jev.diff_screen import screen as fn
    try:
        report = fn(text)
    except Exception:
        return True
    if getattr(report, "degraded", False):
        return True
    return bool(getattr(report, "suspicious", 0))


def close_quiet_finished(done, terminals, procs, lane_dirs, now):
    closed = []
    for handle in done:
        tree = lane_dirs.get(handle) or (terminals.get(handle) or {}).get("worktreePath") or ""
        hp = procs.get(handle)
        commands = [item.comm for item in hp.procs] if hp else []
        if not shell_may_close(proven_clean=tree_proven_clean(tree), commands=commands):
            continue
        if tree and jev_blocks_close(lane_diff(tree)):
            log_action({"ts": now, "handle": handle, "action": "journal", "note": "jev не пустил", "tree": tree})
            continue
        if not close_registered(handle):
            continue
        if hp and not hp.pty_alive:
            kill_procs(hp.pids(), hp.sessions())
        log_action({"ts": now, "handle": handle, "action": "close", "note": "УДАЛЕНО", "tree": tree})
        closed.append(handle)
    return closed


def close_registered(handle: str) -> bool:
    proc = subprocess.run(
        [ORCA, "terminal", "close", "--terminal", handle, "--json"],
        capture_output=True, text=True, timeout=30,
    )
    return proc.returncode == 0


def _unpushed_note(handle: str, terminals: dict[str, dict],
                   lane_dirs: dict[str, str]) -> str | None:
    """Почему панель нельзя гасить: в дереве её полосы незапушенная работа.

    Дерево — из реестра (запись по ручке), иначе worktreePath панели. Функция
    берётся импортом lane_relay.unpushed_work, копия запрещена (наряд A-panel,
    A2). Дерева нет или lane_relay недоступен — проверки нет (None): панель
    судится по прежним признакам.
    """
    if lane_relay is None:
        return None
    tree = lane_dirs.get(handle) or (terminals.get(handle) or {}).get("worktreePath") or ""
    if not tree or not os.path.isdir(tree):
        return None
    try:
        return lane_relay.unpushed_work(Path(tree))
    except Exception:  # noqa: BLE001 — проверка сохранности не роняет уборку
        return None


@dataclass
class Proc:
    pid: int
    ppid: int
    pgrp: int
    session: int
    cpu: float
    rss_kb: int
    start: float
    fds: list[str]
    comm: str


@dataclass
class HandleProcs:
    handle: str
    procs: list[Proc] = field(default_factory=list)
    worktree_id: str = ""  # ORCA_WORKTREE_ID из окружения: дерево сироты без панели

    @property
    def rss_mb(self) -> float:
        return sum(p.rss_kb for p in self.procs) / 1024

    @property
    def pty_alive(self) -> bool:
        return any(f.startswith("/dev/pts/") for p in self.procs for f in p.fds)

    @property
    def oldest_start(self) -> float:
        return min((p.start for p in self.procs), default=time.time())

    def pids(self) -> set[int]:
        return {p.pid for p in self.procs}

    def sessions(self) -> set[int]:
        return {p.session for p in self.procs}

    def cpu(self) -> dict[int, float]:
        return {p.pid: p.cpu for p in self.procs}


def _read(path) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return b""


def _boot_time() -> float:
    return time.time() - float(_read("/proc/uptime").decode().split()[0])


def _readlink(path) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return ""


def scan_processes() -> dict[str, HandleProcs]:
    boot = _boot_time()
    out: dict[str, HandleProcs] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        handle = None
        wt_id = ""
        for kv in _read(f"/proc/{pid}/environ").split(b"\0"):
            if kv.startswith(b"ORCA_TERMINAL_HANDLE="):
                handle = kv.split(b"=", 1)[1].decode("utf-8", "replace")
            elif kv.startswith(b"ORCA_WORKTREE_ID="):
                wt_id = kv.split(b"=", 1)[1].decode("utf-8", "replace")
        if not handle:
            continue
        stat = _read(f"/proc/{pid}/stat").decode("utf-8", "replace")
        if ")" not in stat:
            continue
        f = stat.rsplit(")", 1)[1].split()
        try:
            ppid, pgrp, session = int(f[1]), int(f[2]), int(f[3])
            cpu = (int(f[11]) + int(f[12])) / CLK
            start = boot + int(f[19]) / CLK
        except (IndexError, ValueError):
            continue
        rss = 0
        for line in _read(f"/proc/{pid}/status").decode("utf-8", "replace").splitlines():
            if line.startswith("VmRSS:"):
                rss = int(line.split()[1])
                break
        comm = _read(f"/proc/{pid}/comm").decode("utf-8", "replace").strip()
        fds = [t for t in (_readlink(f"/proc/{pid}/fd/{cd}") for cd in (0, 1, 2)) if t]
        hp = out.setdefault(handle, HandleProcs(handle))
        if wt_id and not hp.worktree_id:
            hp.worktree_id = wt_id
        hp.procs.append(
            Proc(pid, ppid, pgrp, session, cpu, rss, start, fds, comm)
        )
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Reap orphaned/idle Orca terminal processes")
    p.add_argument("--apply", action="store_true", help="actually reap (default: report only)")
    p.add_argument("--close-idle", action="store_true",
                   help="also close registered lanes idle past the grace window")
    p.add_argument("--grace-min", type=int, default=20,
                   help="keep anything active within this many minutes (default 20)")
    p.add_argument("--budget", type=int, default=30, help="warn above this many live terminals")
    knock = p.add_mutually_exclusive_group()
    knock.add_argument("--knock", action="store_true",
                       help="стучать оркестраторам всегда (по умолчанию — только безголовому запуску)")
    knock.add_argument("--no-knock", action="store_true", help="не стучать оркестраторам")
    p.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Наряд runner-permit: юнит обновил это дерево (fetch + checkout --detach
    # origin/main в ExecStartPre) — сразу после шага обновления кладём свежую
    # копию hw_permit.py туда, где её видят раннеры GitHub (Dev закрыт им
    # через InaccessiblePaths). Отказ копирования GC не роняет.
    try:
        import permit_copy

        permit_copy.sync_permit_copy()
    except Exception as exc:  # noqa: BLE001 — копия необязательна для работы GC
        print(f"hw-permit: копия для раннеров не обновлена ({str(exc)[:120]})", file=sys.stderr)
    try:
        terminals = load_terminals()
        worktrees = load_worktrees()
        workers = load_workers()
        procs = scan_processes()
    except Exception as exc:  # noqa: BLE001 — any observation failure must be inert
        print(f"Окна: не удалось наблюдать ({str(exc)[:160]}) — ничего не тронуто.")
        return 2

    # Fail-closed: a valid but empty terminal list while /proc still shows
    # handle-bearing processes means the observation is untrustworthy.
    if not terminals and procs:
        print("Окна: список окон пуст, а /proc видит процессы. Скрипт слеп, ничего не тронуто.")
        return 2

    now = time.time()
    state = load_state()
    self_handle = os.environ.get("ORCA_TERMINAL_HANDLE")
    self_wt = os.environ.get("ORCA_WORKTREE_ID")
    env_keep = {h.strip() for h in os.environ.get("ORCA_GC_KEEP", "").split(",") if h.strip()}
    file_keep = keep_file_entries()
    try:
        lane_stages = handle_lane_stages(terminals, procs, worktrees)
    except Exception as exc:  # noqa: BLE001 — стадии не роняют наблюдение
        print(f"реестр полос не прочитан ({str(exc)[:120]}) — стадии старта не учтены")
        lane_stages = {}

    # Видимость панелей (владелец 21.09): реестровые панели полос защищены,
    # агентная панель вне раскладки — нарушение. Наряд A-panel, A2: раскладка
    # или реестр не прочитаны — доказательства неполны, нарушения не ищутся
    # ВООБЩЕ и разрушительные действия запрещены: пустая раскладка, прочитанная
    # как «все панели вне вкладок», делала нарушителем каждую живую панель
    # (live 21.09 16:10: «раскладка не прочитана» и два reap-violation на --apply).
    gc_disabled = ""
    try:
        registered, lane_tabs_ids, lane_dirs = registered_lane_panels()
    except Exception as exc:  # noqa: BLE001 — неполные доказательства, не падение
        gc_disabled = f"реестр панелей полос не прочитан ({str(exc)[:120]})"
        registered, lane_tabs_ids, lane_dirs = set(), set(), {}
    attached, lane_tab_panels = set(), set()
    if not gc_disabled:
        try:
            layout_data = load_layout()
        except Exception as exc:  # noqa: BLE001
            gc_disabled = f"раскладка не прочитана ({str(exc)[:120]})"
        else:
            raw_layouts = layout_data.get("visualLayouts") if isinstance(layout_data, dict) else None
            if not isinstance(layout_data, dict):
                gc_disabled = "visualLayouts отсутствуют"
            elif isinstance(raw_layouts, list):
                if "truncated" in layout_data and layout_data["truncated"] is not False:
                    gc_disabled = "раскладка усечена (truncated)"
                elif "terminals" in layout_data and not isinstance(layout_data["terminals"], list):
                    gc_disabled = "некорректный список terminals в раскладке"
                elif "totalCount" in layout_data and (
                    type(layout_data["totalCount"]) is not int
                    or ("terminals" in layout_data and layout_data["totalCount"] != len(layout_data["terminals"]))
                    or ("terminals" not in layout_data and layout_data["totalCount"] != 0)
                ):
                    gc_disabled = "раскладка неполная (totalCount)"
                else:
                    if "terminals" in layout_data:
                        try:
                            _validate_terminal_items(layout_data["terminals"])
                        except RuntimeError as exc:
                            gc_disabled = f"некорректный список terminals в раскладке ({exc})"
                    if not gc_disabled:
                        bad_layout = _invalid_visual_layouts_reason(raw_layouts)
                        if bad_layout:
                            gc_disabled = bad_layout
                        else:
                            attached, lane_tab_panels = attached_handles(layout_data, lane_tabs_ids)
            elif (
                "visualLayouts" not in layout_data
                and isinstance(layout_data.get("terminals"), list)
                and len(layout_data["terminals"]) == 0
                and type(layout_data.get("totalCount")) is int
                and layout_data.get("totalCount") == 0
                and layout_data.get("truncated") is False
                and not terminals
            ):
                # Orca 1.4.320 omits visualLayouts when jnS() returns [] (0 live terminals).
                attached, lane_tab_panels = set(), set()
            else:
                gc_disabled = "visualLayouts отсутствуют"
    if gc_disabled:
        # 21.09: без раскладки «вне вкладки» недоказуемо — вердиктов-нарушений
        # нет. Наряд A-panel, A2: неполные доказательства запрещают и
        # разрушительные действия (close/kill), не только поиск нарушений.
        print(f"раскладка/реестр не прочитаны — уборка отключена ({gc_disabled})")
    lane_panels = registered | lane_tab_panels

    verdicts, _ = classify(terminals, procs, worktrees, workers, env_keep, file_keep,
                           self_handle, self_wt, state, args.close_idle, args.grace_min, now,
                           lane_stages=lane_stages, lane_panels=lane_panels)
    # 21.09: без раскладки «вне вкладки» недоказуемо — вердиктов-нарушений нет
    # (слова «нарушения не ищутся» раньше были неправдой: пустой attached делал
    # нарушением КАЖДУЮ агентную панель). Наряд A-panel, A2: при неполных
    # доказательствах (раскладка ИЛИ реестр) нарушения не ищутся вовсе,
    # а разрушительные действия запрещены целиком.
    if not gc_disabled:
        verdicts += agent_panel_violations(terminals, attached, registered, procs, self_wt)
    verdicts.sort(key=lambda v: v.handle)
    applicable = [v for v in verdicts if v.action.startswith("reap")]

    if not args.json:
        print(render(verdicts, args.budget))

    # Брошенные панели не убираются никогда, поэтому о них говорим в обоих
    # режимах: иначе предупреждение пропадает ровно там, где оно нужно.
    done = finished_lanes(terminals, worktrees, now=now, lane_stages=lane_stages)
    if done and not gc_disabled:
        closed = close_quiet_finished(done, terminals, procs, lane_dirs, now)
        done = [handle for handle in done if handle not in set(closed)]
    if done and not args.json:
        print("\nПолоса кончилась, панель висит — решает человек:")
        for handle in done:
            print(f"  ? {handle[:30]:32} агента в панели больше нет")

    if args.json:
        print(json.dumps({"verdicts": [v.__dict__ for v in verdicts],
                          "finished_lanes": done}, ensure_ascii=False))

    reason_handles = sorted([v.handle for v in applicable] + done)
    # Стучит только безголовый запуск (таймер): агент в панели сам видит отчёт.
    # Явные флаги --knock/--no-knock старше правила.
    if args.knock:
        knock_on = True
    elif args.no_knock:
        knock_on = False
    else:
        knock_on = not self_handle
    if not args.apply and reason_handles and knock_on:
        # Адресация стука — по книге и вкладкам (владелец 14.09), не «всем»:
        # получателей, пометки и повторы по каждому получателю решает
        # notify_orchestrators через resolve_recipients. Панели полос полос
        # получателями не бывают (21.09 11:20).
        notify_orchestrators(
            orchestrator_handles(terminals, worktrees, lane_panels), applicable, state, now, done,
            terminals=terminals, worktrees=worktrees, book=load_book(),
            orphan_wt={h: hp.worktree_id for h, hp in procs.items() if hp.worktree_id},
            lane_panels=lane_panels,
        )

    # Persist the CPU baseline for every handle, including this run's survivors.
    for handle, hp in procs.items():
        rec = state.setdefault(handle, {})
        rec["cpu"] = {str(pid): cpu for pid, cpu in hp.cpu().items()}
        rec["ts"] = now
    save_state(state)

    if args.apply and gc_disabled:
        print("\n--apply отменён: раскладка/реестр не прочитаны — уборка отключена.")
        return 2
    # Без флага таймер снимает только сироту: окна уже нет. Тишину живой панели
    # и прочие reap по-прежнему режет только явный --apply.
    chosen = applicable if args.apply else [v for v in applicable if v.action == "reap-orphan"]
    if chosen and not gc_disabled:
        applied: list[Verdict] = []
        for v in chosen:
            # Наряд A-panel, A2: незапушенная работа в дереве полосы панели —
            # только отчёт, ничего не закрывается и не убивается.
            note = _unpushed_note(v.handle, terminals, lane_dirs)
            if note:
                print(f"  ? {v.handle[:30]:32} работа не сохранена ({note}) — не убирается")
                continue
            hp = procs.get(v.handle)
            if v.action in ("reap-orphan", "reap-violation"):
                if v.handle in terminals:
                    close_registered(v.handle)
                if hp:
                    kill_procs(hp.pids(), hp.sessions())
            else:
                close_registered(v.handle)
            log_action({"ts": now, "handle": v.handle, "action": v.action,
                        "reason": v.reason, "rss_mb": round(v.rss_mb, 1)})
            applied.append(v)
        if not args.json:
            if applied:
                # Отчёт уже напечатан выше; здесь только итог, без второго счёта окон.
                print(f"\nПрименено: {len(applied)}.")

    # Наряд mem-reaper п.6: долгий поиск по всему диску убивается по PID.
    protected = {v.handle for v in verdicts if v.action == "keep"} | env_keep | file_keep
    root_kills = root_scan_kills(procs, protected, now)
    for handle, pid, why in root_kills:
        if not args.json:
            print(f"  ✂ {handle[:30]:32} поиск по / — {why}")
    if args.apply and root_kills and not gc_disabled:
        for handle, pid, why in root_kills:
            kill_by_pids({pid})
            log_action({"ts": now, "handle": handle, "action": "kill-root-scan",
                        "pid": pid, "reason": why})
    # Наряд mem-reaper п.3: пустые группы lane-* старше 10 мин — rmdir (--apply).
    empty_groups = reap_empty_lane_groups(now)
    for rec in empty_groups:
        if not args.json:
            print(f"  ✂ пустая группа {Path(rec['group']).name} ({rec['age_min']:.0f} мин)")
        if args.apply and not gc_disabled:
            try:
                os.rmdir(rec["group"])
            except OSError as exc:
                print(f"    не убрать {rec['group']}: {exc}")
                continue
            log_action({"ts": now, "action": "rmdir-empty-lane-group", **rec})

    too_many = len(terminals) > args.budget
    return 1 if (applicable or too_many) else 0


if __name__ == "__main__":
    raise SystemExit(main())
