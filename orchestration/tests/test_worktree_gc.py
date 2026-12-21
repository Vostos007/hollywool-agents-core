"""Тесты уборщика рабочих деревьев: настоящий временный git-репозиторий,
никаких подделок. Сценарии — NARYAD.md (worktree-gc, 12.09.2026).
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "orchestration"
# Юнит оркестрации остался в репозитории-источнике (deploy/ в перенос наряда
# не входит): пин ExecStart проверяется тестом там, где лежит юнит. Здесь тест
# остаётся текстом без ослабления проверок и пропускается только по его отсутствию.
UNIT = REPO_ROOT / "deploy" / "systemd" / "orca-terminal-gc.service"
UNIT_PIN = pytest.mark.skipif(
    not UNIT.is_file(), reason=f"юнит {UNIT} в этом репозитории нет: пин ExecStart живёт в источнике"
)

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

MODULE = SCRIPTS / "worktree_gc.py"
spec = importlib.util.spec_from_file_location("worktree_gc", MODULE)
assert spec is not None and spec.loader is not None
wg = importlib.util.module_from_spec(spec)
sys.modules.setdefault("worktree_gc", wg)
spec.loader.exec_module(wg)


def git(repo: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )


def make_repo(tmp_path: pathlib.Path, name: str = "repo") -> pathlib.Path:
    repo = tmp_path / name
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    git(repo, "config", "user.email", "t@example.test")
    git(repo, "config", "user.name", "t")
    (repo / "tracked.txt").write_text("one\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")
    return repo


def add_worktree(repo: pathlib.Path, name: str, branch: str | None = None) -> pathlib.Path:
    branch = branch or name
    path = repo.parent / name
    git(repo, "worktree", "add", "-b", branch, str(path))
    return path


def scan_json(tmp_path: pathlib.Path, *extra: str) -> list[dict]:
    proc = subprocess.run(
        [sys.executable, str(MODULE), "--root", str(tmp_path), "--grace-min", "0",
         "--json", *extra],
        capture_output=True, text=True, check=False,
    )
    body = json.loads(proc.stdout)
    return [w for r in body["repos"] for w in r["worktrees"]]


def git_dir_of(tree: pathlib.Path) -> pathlib.Path:
    """Каталог метаданных привязанного дерева (файл `.git` ведёт в него)."""
    for line in (tree / ".git").read_text().splitlines():
        if line.startswith("gitdir:"):
            return pathlib.Path(line.split(":", 1)[1].strip())
    raise AssertionError("в .git-файле дерева нет строки gitdir:")


def backdate(tree: pathlib.Path) -> None:
    """Постарить все метки времени, из которых складывается покой дерева."""
    old = time.time() - 7200
    meta = git_dir_of(tree)
    candidates = [meta / "index", meta / "HEAD"]
    candidates += [p for p in tree.iterdir() if p.is_file()]
    for p in candidates:
        os.utime(p, (old, old))


def age_tree(tree: pathlib.Path) -> None:
    """Доказанный покой. Постарить файлы и HEAD, примиряющим статусом свести кэш
    индекса к этим меткам, затем постарить сам индекс — но чуть новее кэшированных
    меток записей: индекс ровно вровень с записями git считает расово-сомнительным
    и переписывает при первом же статусе, и свежесть возвращается."""
    old = time.time() - 7200
    meta = git_dir_of(tree)
    for p in tree.iterdir():
        if p.is_file():
            os.utime(p, (old, old))
    os.utime(meta / "HEAD", (old, old))
    subprocess.run(["git", "-C", str(tree), "status", "--porcelain"],
                   capture_output=True, text=True, check=False)
    os.utime(meta / "index", (old + 30, old + 30))


def test_dead_clean_tree_verdict_remove_and_apply_releases_it(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    wt = add_worktree(repo, "lane-clean", "feat/lane-clean")

    trees = scan_json(tmp_path)
    assert [t["verdict"] for t in trees] == ["убрать"]
    assert {k for t in trees for k in t} >= {"path", "branch", "verdict", "in_ram",
                                             "dirty_files", "procs"}
    assert wt.exists()

    calls: list[list[str]] = []
    real_run = subprocess.run

    def spy(args, **kwargs):
        calls.append(list(args))
        return real_run(args, **kwargs)

    monkeypatch.setattr(wg.subprocess, "run", spy)
    journal: list[dict] = []
    monkeypatch.setattr(wg.terminal_gc, "log_action", journal.append)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = wg.main(["--root", str(tmp_path), "--grace-min", "0", "--apply"])
    out = buf.getvalue()
    assert rc == 1
    assert not wt.exists(), "--apply обязан снять мёртвое чистое дерево"
    assert git(repo, "rev-parse", "--verify", "feat/lane-clean").returncode == 0, \
        "ветка при уборке дерева остаётся"
    assert any("prune" in parts for parts in calls), "после снятия вызван worktree prune"
    assert any("remove" in parts and "--force" in parts and str(wt) in parts
               for parts in calls)
    assert "УДАЛЕНО: " in out
    assert [r["action"] for r in journal] == ["worktree-remove"], \
        "удаление записано в журнал actions.jsonl"


def test_dead_dirty_tree_verdict_dirty_and_apply_spares_it(tmp_path):
    repo = make_repo(tmp_path)
    wt = add_worktree(repo, "lane-dirty", "feat/lane-dirty")
    (wt / "tracked.txt").write_text("changed\n")

    trees = scan_json(tmp_path)
    assert len(trees) == 1
    assert trees[0]["verdict"] == "грязное"
    assert trees[0]["dirty_files"] == ["tracked.txt"]

    subprocess.run(
        [sys.executable, str(MODULE), "--root", str(tmp_path), "--grace-min", "0", "--apply"],
        capture_output=True, text=True, check=True,
    )
    assert wt.exists(), "грязное дерево --apply не трогает"


def test_dead_tree_with_single_untracked_file_verdict_remove(tmp_path):
    repo = make_repo(tmp_path)
    wt = add_worktree(repo, "lane-raw", "feat/lane-raw")
    (wt / "NARYAD.md").write_text("сырьё полосы\n")

    trees = scan_json(tmp_path)
    assert len(trees) == 1
    assert trees[0]["verdict"] == "убрать"
    assert trees[0]["dirty_files"] == [], "неучтённые ?? не считаются грязью"


def test_tree_with_live_process_verdict_alive_and_apply_spares_it(tmp_path):
    repo = make_repo(tmp_path)
    wt = add_worktree(repo, "lane-live", "feat/lane-live")
    proc = subprocess.Popen(["sleep", "30"], cwd=str(wt))
    try:
        trees = scan_json(tmp_path)
        assert len(trees) == 1
        assert trees[0]["verdict"] == "живое"
        assert trees[0]["procs"], "в дереве виден процесс с cwd внутри"

        subprocess.run(
            [sys.executable, str(MODULE), "--root", str(tmp_path), "--grace-min", "0", "--apply"],
            capture_output=True, text=True, check=True,
        )
        assert wt.exists(), "живое дерево --apply не трогает"
    finally:
        proc.kill()
        proc.wait()


def test_in_ram_flag_comes_from_the_dedicated_predicate(tmp_path, monkeypatch):
    assert wg.in_ram("/tmp/lane") is True
    assert wg.in_ram("/private/tmp/lane") is True
    assert wg.in_ram("/tmpfoo/lane") is False
    assert wg.in_ram("/var/lib/lane") is False
    assert wg.in_ram("x/tmp/lane") is False

    repo = make_repo(tmp_path)
    add_worktree(repo, "lane-ram", "feat/lane-ram")
    monkeypatch.setattr(wg, "in_ram", lambda path: True)
    trees = wg.scan_repo(repo)
    assert len(trees) == 1
    assert trees[0].in_ram is True


def test_main_copy_and_main_tools_never_in_remove_list(tmp_path):
    repo = make_repo(tmp_path)
    main_tools = tmp_path / "project" / "orca" / "workspaces" / "abc" / "main-tools"
    git(repo, "worktree", "add", "-b", "feat/main-tools", str(main_tools))
    spare = add_worktree(repo, "lane-spare", "feat/lane-spare")
    (spare / "tracked.txt").write_text("changed\n")  # живой кандидат рядом, для контраста

    proc = subprocess.run(
        [sys.executable, str(MODULE), "--root", str(tmp_path), "--json", "--apply"],
        capture_output=True, text=True, check=True,
    )
    trees = [w for r in json.loads(proc.stdout)["repos"] for w in r["worktrees"]]
    paths = {t["path"] for t in trees}
    assert str(repo) not in paths, "основная копия не судится и не убирается"
    assert str(main_tools) not in paths, "main-tools не судится и не убирается"
    assert {t["path"] for t in trees} == {str(spare)}
    assert repo.exists() and main_tools.exists()


def test_apply_with_permission_denied_reports_and_survives(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    wt = add_worktree(repo, "lane-denied", "feat/lane-denied")
    real_run = subprocess.run

    def denying_run(args, **kwargs):
        if "remove" in args:
            raise PermissionError(13, "Permission denied")
        return real_run(args, **kwargs)

    monkeypatch.setattr(wg.subprocess, "run", denying_run)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = wg.main(["--root", str(tmp_path), "--grace-min", "0", "--apply"])
    out = buf.getvalue()
    assert rc == 1
    assert wt.exists(), "неубранное дерево остаётся на месте"
    assert "не смог убрать, владелец " in out
    assert "чужой владелец" not in out, "владелец называется по stat, а не словом «чужой»"
    assert "Permission denied" in out, "ошибка печатается словами"
    assert "PermissionError(" not in out and "Command '" not in out, "без repr объектов"


def test_apply_with_emptied_dir_reports_parent_owner_and_prunes(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    wt = add_worktree(repo, "lane-rootparent", "feat/lane-rootparent")

    real_run = subprocess.run

    def git_like_remove(args, **kwargs):
        if "remove" in args:
            for child in wt.iterdir():
                shutil.rmtree(child) if child.is_dir() else child.unlink()
            raise subprocess.CalledProcessError(
                1, args, output="", stderr="fatal: could not remove worktree directory")
        return real_run(args, **kwargs)

    monkeypatch.setattr(wg.subprocess, "run", git_like_remove)
    monkeypatch.setattr(wg, "_owner_name", lambda path: "root")
    journal: list[dict] = []
    monkeypatch.setattr(wg.terminal_gc, "log_action", journal.append)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = wg.main(["--root", str(tmp_path), "--grace-min", "0", "--apply"])
    out = buf.getvalue()
    assert rc == 1
    assert (f"каталог опустошён, пустую папку не дал снять родитель "
            f"(владелец root): {wt}") in out
    assert "чужой владелец" not in out and "не смог убрать" not in out
    assert wt.is_dir() and not any(wt.iterdir()), "каталог остался, но пустой"
    assert any(r["action"] == "worktree-remove" for r in journal)
    assert str(wt) not in git(repo, "worktree", "list", "--porcelain").stdout, \
        "prune вызван и снял запись, хотя папку снять не дали"


def test_apply_failure_reports_owner_and_stderr_words_not_repr(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    wt = add_worktree(repo, "lane-stuck", "feat/lane-stuck")

    real_run = subprocess.run

    def failing_remove(args, **kwargs):
        if "remove" in args:
            raise subprocess.CalledProcessError(
                1, args, output="",
                stderr="fatal: unable to remove worktree: Directory not empty")
        return real_run(args, **kwargs)

    monkeypatch.setattr(wg.subprocess, "run", failing_remove)
    monkeypatch.setattr(wg, "_owner_name", lambda path: "orca")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = wg.main(["--root", str(tmp_path), "--grace-min", "0", "--apply"])
    out = buf.getvalue()
    assert rc == 1
    assert (f"не смог убрать, владелец orca: {wt}: "
            f"fatal: unable to remove worktree: Directory not empty") in out
    assert "CalledProcessError" not in out and "Command '" not in out, "без repr объектов"
    assert wt.exists()


def test_missing_directory_record_pruned_without_remove_and_marked_in_report(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    wt = add_worktree(repo, "lane-gone", "feat/lane-gone")
    shutil.rmtree(wt)  # каталога на диске нет, регистрация в репозитории осталась

    trees = scan_json(tmp_path)
    assert [t["verdict"] for t in trees] == ["убрать"]

    report = subprocess.run(
        [sys.executable, str(MODULE), "--root", str(tmp_path)],
        capture_output=True, text=True, check=False,
    )
    assert "каталога нет" in report.stdout, "отчёт помечает запись без каталога"

    journal: list[dict] = []
    monkeypatch.setattr(wg.terminal_gc, "log_action", journal.append)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = wg.main(["--root", str(tmp_path), "--grace-min", "0", "--apply"])
    out = buf.getvalue()
    assert rc == 1
    assert f"запись без каталога снята из списка: {wt}" in out
    assert [r["action"] for r in journal] == ["worktree-prune"], "remove по отсутствующему каталогу не зовётся"
    assert str(wt) not in git(repo, "worktree", "list", "--porcelain").stdout, \
        "prune снял запись из списка деревьев"


def test_untracked_non_raw_file_makes_tree_dirty(tmp_path):
    repo = make_repo(tmp_path)
    raw_names = ["NARYAD.md", "RESULT.md", "ALIVE", "BRIEF.md",
                 "CODEX_ROUND2.md", "CODEX_ROUND10-final.md"]
    for i, name in enumerate(raw_names):
        wt = add_worktree(repo, f"raw-{i}", f"feat/raw-{i}")
        (wt / name).write_text("сырьё полосы\n")
    hot = add_worktree(repo, "raw-hot", "feat/raw-hot")
    (hot / "notes.txt").write_text("не сырьё\n")

    trees = {t["path"]: t for t in scan_json(tmp_path)}
    assert trees[str(hot)]["verdict"] == "грязное"
    assert trees[str(hot)]["dirty_files"] == ["notes.txt"]
    for i in range(len(raw_names)):
        wt = repo.parent / f"raw-{i}"
        assert trees[str(wt)]["verdict"] == "убрать", f"{raw_names[i]} — сырье, не грязь"
        assert trees[str(wt)]["dirty_files"] == []


def test_unmerged_and_typechange_tracked_states_are_dirty(tmp_path):
    repo = make_repo(tmp_path)
    conflict = add_worktree(repo, "lane-conflict", "feat/lane-conflict")
    (conflict / "tracked.txt").write_text("side\n")
    git(conflict, "commit", "-am", "side")
    (repo / "tracked.txt").write_text("main side\n")
    git(repo, "commit", "-am", "main side")
    subprocess.run(["git", "-C", str(conflict), "merge", "main"],
                   capture_output=True, text=True, check=False)  # настоящий UU-конфликт

    typechange = add_worktree(repo, "lane-typechange", "feat/lane-typechange")
    (typechange / "tracked.txt").unlink()
    os.symlink("elsewhere", typechange / "tracked.txt")  # настоящее T-состояние

    trees = {t["path"]: t for t in scan_json(tmp_path)}
    for wt in (conflict, typechange):
        assert trees[str(wt)]["verdict"] == "грязное", str(wt)
        assert "tracked.txt" in trees[str(wt)]["dirty_files"], str(wt)


def test_status_failure_fails_closed(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    wt = add_worktree(repo, "lane-broken", "feat/lane-broken")
    (wt / ".git").unlink()  # настоящая поломка: git status вернёт не ноль

    trees = {t["path"]: t for t in scan_json(tmp_path)}
    assert trees[str(wt)]["verdict"] == "грязное", "чистота не доказана — грязное"
    assert trees[str(wt)]["state_unknown"] is True
    assert trees[str(wt)]["dirty_files"] == []

    report = subprocess.run(
        [sys.executable, str(MODULE), "--root", str(tmp_path), "--grace-min", "0"],
        capture_output=True, text=True, check=False,
    )
    assert "состояние не доказано" in report.stdout

    subprocess.run(
        [sys.executable, str(MODULE), "--root", str(tmp_path), "--grace-min", "0",
         "--apply"],
        capture_output=True, text=True, check=False,
    )
    assert wt.exists(), "недоказанное дерево --apply не трогает"

    fresh = add_worktree(repo, "lane-timeout", "feat/lane-timeout")
    real_run = subprocess.run

    def slow_status(args, **kwargs):
        if "status" in args and str(wt) in args:
            raise subprocess.TimeoutExpired(args, 60)
        return real_run(args, **kwargs)

    monkeypatch.setattr(wg.subprocess, "run", slow_status)
    timed_out = wg.scan_repo(repo, grace_min=0)
    by_path = {t.path: t for t in timed_out}
    assert by_path[str(wt)].verdict == "грязное"
    assert by_path[str(wt)].state_unknown is True
    assert by_path[str(fresh)].state_unknown is False


def test_recently_changed_tree_verdict_fresh_and_spared(tmp_path):
    repo = make_repo(tmp_path)
    wt = add_worktree(repo, "lane-fresh", "feat/lane-fresh")

    trees = wg.scan_repo(repo, grace_min=30)
    assert trees[0].verdict == "живое, недавно менялось", "свежее дерево под милостью"

    age_tree(wt)
    trees = wg.scan_repo(repo, grace_min=30)
    assert trees[0].verdict == "убрать", "постаренное дерево милость не держит"

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = wg.main(["--root", str(tmp_path), "--apply"])  # умолчание — 30 минут
    assert rc == 1
    assert not wt.exists(), "после доказанного покоя дерево снимается"


def test_apply_recomputes_verdict_and_changes_mind(tmp_path):
    repo = make_repo(tmp_path)
    wt = add_worktree(repo, "lane-rethink", "feat/lane-rethink")
    age_tree(wt)
    # приговор из старого скана: дерево мёртвое и старое
    stale = wg.Worktree(path=str(wt), branch="feat/lane-rethink", verdict=wg.VERDICT_REMOVE)

    os.utime(wt / "tracked.txt")  # дерево тронуто уже после скана: не грязь, но свежесть
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        wg.apply_removals(repo, [stale], grace_min=30)
    out = buf.getvalue()
    assert f"передумал: живое, недавно менялось: {wt}" in out
    assert wt.exists(), "передуманное дерево не снимается"
    assert "УДАЛЕНО" not in out


def test_unreadable_repo_is_skipped_and_named(tmp_path, capsys):
    # 05.11: папка без права входа роняла весь отчёт PermissionError на проверке .git.
    good = tmp_path / "good"
    (good / ".git").mkdir(parents=True)
    closed = tmp_path / "closed"
    (closed / ".git").mkdir(parents=True)
    closed.chmod(0)
    try:
        if os.access(closed, os.X_OK):
            pytest.skip("процесс обходит права файловой системы")
        assert wg.discover_repos(tmp_path) == [good]
    finally:
        closed.chmod(0o700)
    assert str(closed) in capsys.readouterr().err


def test_unreadable_root_is_named(tmp_path, capsys):
    closed = tmp_path / "root"
    closed.mkdir()
    closed.chmod(0)
    try:
        if os.access(closed, os.R_OK):
            pytest.skip("процесс обходит права файловой системы")
        assert wg.discover_repos(closed) == []
    finally:
        closed.chmod(0o700)
    assert str(closed) in capsys.readouterr().err
