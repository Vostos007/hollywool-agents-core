#!/usr/bin/env python3
"""Worktree GC: уборщик мёртвых рабочих деревьев по всем репозиториям.

По умолчанию только отчёт. `--apply` убирает приговорённые деревья
(`git worktree remove --force` + `prune`); ветки не удаляются, грязные и живые
деревья не трогаются. Основная копия репозитория и деревья
`orca/workspaces/*/main-tools` не трогаются никогда. Журнал удалений — тот же
`~/.config/orca/gc/actions.jsonl`, что у scripts/terminal_gc.py; маркеры и
подробности — docs/kb/ORCA_TERMINAL_GC.md, раздел «Деревья».
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import os
import pwd
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

try:  # сосед по orchestration/ при прямом запуске
    import terminal_gc
except ImportError:  # импорт как orchestration.* из тестов
    from orchestration import terminal_gc

DEFAULT_ROOT = Path(os.environ.get("DEV_ROOT", "~/Dev")).expanduser()
JUNK_COMM = {"chromium", "chrome_crashpad", "xdg-open", "xmessage"}
MAIN_TOOLS_GLOB = "*/orca/workspaces/*/main-tools"
VERDICT_ALIVE = "живое"
VERDICT_DIRTY = "грязное"
VERDICT_FRESH = "живое, недавно менялось"
VERDICT_REMOVE = "убрать"
# Наряд lane-park-20261019: дерево припаркованной полосы уборке не подлежит —
# воркер остановлен сознательно, полоса вернётся `lane resume`.
VERDICT_PARKED = "паркована — не трогаю"
# Сырьё полосы: неучтённые файлы с этими именами грязью не считаются.
RAW_STRIP_FILES = {"NARYAD.md", "RESULT.md", "ALIVE", "BRIEF.md"}
RAW_STRIP_GLOBS = ("CODEX_ROUND*.md",)
DEFAULT_GRACE_MIN = 30


@dataclass
class Worktree:
    path: str
    branch: str
    verdict: str = VERDICT_REMOVE
    in_ram: bool = False
    dirty_files: list[str] = field(default_factory=list)
    procs: list[int] = field(default_factory=list)
    state_unknown: bool = False


def is_raw_strip(name: str) -> bool:
    return name in RAW_STRIP_FILES or any(fnmatch.fnmatch(name, g) for g in RAW_STRIP_GLOBS)


def in_ram(path: Path) -> bool:
    """Признак «дерево лежит в оперативной памяти»: путь под /tmp/ (tmpfs).

    /private/tmp — тот же tmpfs на macOS; регистрации деревьев переезжают
    между машинами, поэтому алиас считается тоже.
    """
    parts = Path(path).parts
    return (len(parts) >= 2 and parts[0] == os.sep
            and (parts[1] == "tmp" or parts[1:3] == ("private", "tmp")))


def discover_repos(root: Path) -> list[Path]:
    """Основные копии: каталоги первого уровня с `.git` КАТАЛОГОМ. Симлинки мимо."""
    try:
        entries = sorted(root.iterdir())
    except OSError as exc:
        print(f"Пропущен недоступный корень {root}: {exc}", file=sys.stderr)
        return []
    repos = []
    for entry in entries:
        try:
            if not entry.is_symlink() and entry.is_dir() and (entry / ".git").is_dir():
                repos.append(entry)
        except OSError as exc:
            print(f"Пропущен недоступный репозиторий {entry}: {exc}", file=sys.stderr)
    return repos


def is_main_tools(path: str) -> bool:
    return fnmatch.fnmatch(path, MAIN_TOOLS_GLOB)


def parse_worktrees(out: str) -> list[dict]:
    entries: list[dict] = []
    cur: dict | None = None
    for line in out.splitlines():
        if not line.strip():
            cur = None
            continue
        key, _, val = line.partition(" ")
        if key == "worktree":
            cur = {"path": Path(val), "branch": "", "head": ""}
            entries.append(cur)
        elif cur is not None and key == "branch":
            cur["branch"] = val.removeprefix("refs/heads/")
        elif cur is not None and key == "HEAD":
            cur["head"] = val
    return entries


def _comm(pid: int) -> str:
    return terminal_gc._read(f"/proc/{pid}/comm").decode("utf-8", "replace").strip()


def _ppid(pid: int) -> int:
    stat = terminal_gc._read(f"/proc/{pid}/stat").decode("utf-8", "replace")
    if ")" not in stat:
        return -1
    try:
        return int(stat.rsplit(")", 1)[1].split()[1])
    except (IndexError, ValueError):
        return -1


def live_pids(tree: Path) -> list[int]:
    """Процессы, живущие в дереве: cwd внутри, имя не из мусорного списка.

    Голый bash без детей внутри дерева работы не держит, живым он не считается.
    """
    target = tree.resolve()
    inside: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        cwd = terminal_gc._readlink(f"/proc/{pid}/cwd")
        if not cwd:
            continue
        cwd = Path(cwd)
        if cwd == target or target in cwd.parents:
            inside.append(pid)
    candidates = [p for p in inside if _comm(p) not in JUNK_COMM]
    return sorted(p for p in candidates
                  if _comm(p) != "bash" or any(_ppid(q) == p for q in inside))


def dirty_files(tree: Path) -> tuple[list[str], bool]:
    """Правки по учтённым файлам (любые состояния, включая конфликты UU/AA/DD
    и смены типа T/C) плюс неучтённые файлы вне сырья полосы. Второе значение —
    состояние доказать не удалось (fail closed)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(tree), "status", "--porcelain"],
            capture_output=True, text=True, timeout=60, check=False,
        )
    except subprocess.SubprocessError:
        return [], True
    if proc.returncode:
        return [], True
    files = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        if line[0] == "?":
            if not is_raw_strip(line[3:]):
                files.append(line[3:])
            continue
        # Любая буква в XY — изменение или конфликт; пробелы — нет.
        if line[0] != " " or line[1] != " ":
            files.append(line[3:])
    return files, False


def _git_meta_dir(tree: Path) -> Path | None:
    """Каталог метаданных git дерева: у основной копии это `.git`, у привязанного
    дерева — путь из `.git`-файла (там живут index и HEAD)."""
    dot = tree / ".git"
    if dot.is_dir():
        return dot
    if dot.is_file():
        text = terminal_gc._read(str(dot)).decode("utf-8", "replace")
        for line in text.splitlines():
            if line.startswith("gitdir:"):
                target = Path(line.split(":", 1)[1].strip())
                return target if target.is_absolute() else (tree / target)
    return None


def fresh_mtime(tree: Path, grace_min: int, now: float) -> bool:
    """Покой: самый свежий mtime из `.git/index`, `.git/HEAD` и файлов верхнего
    уровня моложе окна --grace-min — дерево недавно менялось, не убирать."""
    if grace_min <= 0:
        return False
    meta = _git_meta_dir(tree)
    paths: list[Path] = []
    if meta:
        paths += [meta / "index", meta / "HEAD"]
    try:
        paths += [p for p in tree.iterdir() if p.is_file()]
    except OSError:
        pass
    newest = None
    for p in paths:
        try:
            m = p.stat().st_mtime
        except OSError:
            continue
        newest = m if newest is None else max(newest, m)
    return newest is not None and newest > now - grace_min * 60


def verdict_of(path: Path, grace_min: int, now: float) -> tuple[str, list[str], bool, list[int]]:
    """Приговор одного дерева: процессы, грязь (fail closed), покой."""
    if not os.path.isdir(path):
        return VERDICT_REMOVE, [], False, []
    procs = live_pids(path)
    if procs:
        return VERDICT_ALIVE, [], False, procs
    dirty, unknown = dirty_files(path)
    if dirty or unknown:
        return VERDICT_DIRTY, dirty, unknown, []
    if fresh_mtime(path, grace_min, now):
        return VERDICT_FRESH, [], False, []
    return VERDICT_REMOVE, [], False, []


def _parked_trees(repo: Path) -> set[str] | None:
    """Припаркованных деревьев больше нет: полос нет (28.10.2026), реестр не читается.

Старое дерево без процессов, грязи и свежей правки убирается как любое другое;
ветка при этом остаётся, а грязное и занятое дерево по-прежнему защищено."""
    return set()


def scan_repo(repo: Path, grace_min: int = 0, now: float | None = None) -> list[Worktree]:
    now = time.time() if now is None else now
    # Реестр не читается (None) — приговор всё равно пересчитывается при apply,
    # где fail-closed: ни одного remove.
    parked = _parked_trees(repo) or set()
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
            capture_output=True, text=True, timeout=60, check=False,
        )
    except subprocess.SubprocessError:
        return []
    if proc.returncode:
        return []
    out = []
    for entry in parse_worktrees(proc.stdout):
        path = entry["path"]
        if path.resolve() == repo.resolve() or is_main_tools(str(path)):
            continue
        branch = entry["branch"] or (entry["head"][:8] if entry["head"] else "")
        with contextlib.suppress(OSError):
            if str(path.resolve()) in parked:
                out.append(Worktree(path=str(path), branch=branch,
                                    verdict=VERDICT_PARKED))
                continue
        verdict, dirty, unknown, procs = verdict_of(path, grace_min, now)
        out.append(Worktree(path=str(path), branch=branch, verdict=verdict,
                            in_ram=in_ram(path), dirty_files=dirty, procs=procs,
                            state_unknown=unknown))
    return out


def scan(roots: list[Path], grace_min: int = DEFAULT_GRACE_MIN) -> list[dict]:
    now = time.time()
    repos = []
    for root in roots:
        for repo in discover_repos(root):
            repos.append({"root": str(repo),
                          "worktrees": scan_repo(repo, grace_min=grace_min, now=now)})
    return repos


def tree_mb(path: str) -> int:
    try:
        proc = subprocess.run(["du", "-sk", path], capture_output=True,
                              text=True, timeout=300, check=False)
        return int(proc.stdout.split()[0]) // 1024
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return 0


def render(repos: list[dict]) -> str:
    trees = [w for r in repos for w in r["worktrees"]]
    alive = [w for w in trees if w.verdict == VERDICT_ALIVE]
    fresh = [w for w in trees if w.verdict == VERDICT_FRESH]
    dirty = [w for w in trees if w.verdict == VERDICT_DIRTY]
    remove = [w for w in trees if w.verdict == VERDICT_REMOVE]
    ram = [w for w in trees if w.in_ram]
    mb = sum(tree_mb(w.path) for w in ram)
    lines = [
        f"Деревьев: {len(trees)} · живых {len(alive)} · грязных {len(dirty)} · "
        f"недавно менялось {len(fresh)} · на уборку {len(remove)} · "
        f"в оперативной памяти {len(ram)} ({mb} МБ)"
    ]
    if dirty:
        lines.append("\nГрязные — мёртвые, но с правками, решать только владельцу:")
        for w in dirty:
            if w.state_unknown:
                lines.append(f"  {w.path} (ветка {w.branch}): состояние не доказано")
                continue
            files = ", ".join(w.dirty_files[:5]) + (" …" if len(w.dirty_files) > 5 else "")
            lines.append(f"  {w.path} (ветка {w.branch}): {files}")
    if fresh:
        lines.append("\nПокой не доказан — недавно менялось, не убираются:")
        for w in fresh:
            lines.append(f"  {w.path} (ветка {w.branch})")
    if remove:
        lines.append("\nНа уборку — мёртвые и чистые, `--apply` убирает, ветки остаются:")
        for w in remove:
            marks = [m for m, on in (("в оперативной памяти", w.in_ram),
                                     ("каталога нет", not os.path.isdir(w.path))) if on]
            note = f", {', '.join(marks)}" if marks else ""
            lines.append(f"  {w.path} (ветка {w.branch}{note})")
    else:
        lines.append("\nУбирать нечего.")
    return "\n".join(lines)


def _owner_name(path) -> str:
    """Имя владельца каталога по stat; неименованный uid печатается числом."""
    try:
        st = os.stat(path)
    except OSError:
        return "?"
    try:
        return pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        return str(st.st_uid)


def apply_removals(repo: Path, trees: list[Worktree], grace_min: int = DEFAULT_GRACE_MIN) -> None:
    now = time.time()
    for w in trees:
        if w.verdict != VERDICT_REMOVE:
            continue
        # MINOR 8 (fail closed): реестр не читается — приговор не доказан,
        # ни одно дерево не снимается.
        parked = _parked_trees(repo)
        if parked is None:
            print("реестр полос не читается — уборка отложена (fail closed)")
            return
        # Между сканом и уборкой дерево могло уйти в зал ожидания: парковка
        # сильнее приговора, снимается только `lane resume`/`lane close`.
        if str(Path(w.path).resolve()) in parked:
            print(f"передумал: {VERDICT_PARKED}: {w.path}")
            continue
        if not os.path.isdir(w.path):
            # Запись пережила каталог (переезд с другой машины, /private/tmp):
            # remove звать не о чем, список чистит prune.
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "prune"],
                check=True, capture_output=True, text=True, timeout=60,
            )
            line = f"запись без каталога снята из списка: {w.path}"
            print(line)
            terminal_gc.log_action({"ts": time.time(), "action": "worktree-prune",
                                    "path": w.path, "branch": w.branch, "detail": line})
            continue
        # Между сканом и уборкой дерево могло ожить, получить правки или свежие
        # метки времени: приговор пересчитывается перед каждым remove.
        new_verdict = verdict_of(Path(w.path), grace_min, now)[0]
        if new_verdict != VERDICT_REMOVE:
            print(f"передумал: {new_verdict}: {w.path}")
            continue
        try:
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "remove", "--force", w.path],
                check=True, capture_output=True, text=True, timeout=300,
            )
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "prune"],
                check=True, capture_output=True, text=True, timeout=60,
            )
        except (PermissionError, subprocess.SubprocessError) as exc:
            words = (getattr(exc, "stderr", "") or "").strip() or str(exc)
            if os.path.isdir(w.path) and not os.listdir(w.path):
                # remove опустошил каталог, но саму папку снять не дал родитель:
                # на снятие папки нужно право записи в родителе, а он чужой
                # (реальный случай — ~/Dev/.codex-worktrees, root).
                owner = _owner_name(Path(w.path).parent)
                line = (f"каталог опустошён, пустую папку не дал снять родитель "
                        f"(владелец {owner}): {w.path}")
                print(line)
                subprocess.run(
                    ["git", "-C", str(repo), "worktree", "prune"],
                    check=False, capture_output=True, text=True, timeout=60,
                )
                terminal_gc.log_action({"ts": time.time(), "action": "worktree-remove",
                                        "path": w.path, "branch": w.branch, "detail": line})
            else:
                owner = _owner_name(w.path)
                print(f"не смог убрать, владелец {owner}: {w.path}: {words[:200]}")
            continue
        line = f"УДАЛЕНО: {w.path} — мёртвое дерево, процессов нет, ветка {w.branch} осталась"
        print(line)
        terminal_gc.log_action({"ts": time.time(), "action": "worktree-remove",
                                "path": w.path, "branch": w.branch, "detail": line})


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Отчёт и уборка мёртвых рабочих деревьев")
    p.add_argument("--root", action="append", type=Path,
                   help=f"корень с репозиториями (можно несколько; по умолчанию {DEFAULT_ROOT})")
    p.add_argument("--apply", action="store_true", help="убрать приговорённые (по умолчанию отчёт)")
    p.add_argument("--grace-min", type=int, default=DEFAULT_GRACE_MIN,
                   help="дерево с метками времени моложе этого окна не убирается "
                        f"(по умолчанию {DEFAULT_GRACE_MIN})")
    p.add_argument("--json", action="store_true", help="машинная форма отчёта")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    roots = args.root or [DEFAULT_ROOT]
    repos = scan(roots, grace_min=args.grace_min)
    if args.json:
        print(json.dumps({"repos": [{"root": r["root"],
                                     "worktrees": [vars(w) for w in r["worktrees"]]}
                                    for r in repos]}, ensure_ascii=False))
    else:
        print(render(repos))
    if args.apply:
        for r in repos:
            apply_removals(Path(r["root"]), r["worktrees"], grace_min=args.grace_min)
    return 1 if any(w.verdict == VERDICT_REMOVE for r in repos for w in r["worktrees"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
