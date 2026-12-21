"""Устойчивая форма записи хука (инцидент 28.10.2026): нет файла хука -> код 0 и строка в журнале;
есть файл -> код и вывод хука без изменений (рабочий отказ с кодом 2 сохраняется)."""
import json
import os
import subprocess
import sys
from pathlib import Path

import register_hook as rh
from register_hook import codex_settings_path, hook_command, merge, settings_path


def _run(command: str, home: Path, stdin: str = "{}") -> subprocess.CompletedProcess:
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    return subprocess.run(command, shell=True, input=stdin, capture_output=True, text=True, env=env)


def test_missing_hook_file_exits_zero_and_logs(tmp_path):
    ghost = tmp_path / "gone" / "hooks" / "worker_lane_contract.py"
    r = _run(hook_command(ghost), tmp_path)
    assert r.returncode == 0 and r.stdout == ""
    log = (tmp_path / ".cache" / "hollywool-hooks" / "missing.log").read_text(encoding="utf-8")
    assert str(ghost) in log and log.split()[0].endswith("Z")
    _run(hook_command(ghost), tmp_path)
    assert len((tmp_path / ".cache" / "hollywool-hooks" / "missing.log").read_text().splitlines()) == 2


def test_missing_hook_file_exits_zero_even_if_log_dir_unwritable(tmp_path):
    (tmp_path / ".cache").write_text("файл вместо каталога", encoding="utf-8")
    assert _run(hook_command(tmp_path / "nope.py"), tmp_path).returncode == 0


def test_existing_hook_exit_code_2_still_blocks(tmp_path):
    hook = tmp_path / "deny.py"
    hook.write_text("import sys\nprint('нельзя', file=sys.stderr)\nsys.exit(2)\n", encoding="utf-8")
    r = _run(hook_command(hook), tmp_path)
    assert r.returncode == 2 and "нельзя" in r.stderr
    assert not (tmp_path / ".cache" / "hollywool-hooks" / "missing.log").exists()


def test_existing_hook_json_deny_and_stdin_pass_through(tmp_path):
    hook = tmp_path / "deny_json.py"
    hook.write_text(
        "import json,sys\np=json.load(sys.stdin)\n"
        "print(json.dumps({'hookSpecificOutput':{'permissionDecision':'deny','reason':p['tool_input']['x']}}))\n",
        encoding="utf-8")
    r = _run(hook_command(hook), tmp_path, json.dumps({"tool_input": {"x": "причина"}}))
    assert r.returncode == 0
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_existing_hook_exit_code_1_passes_through(tmp_path):
    hook = tmp_path / "one.py"
    hook.write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
    assert _run(hook_command(hook), tmp_path).returncode == 1


def test_path_with_space_and_dollar_is_not_expanded(tmp_path):
    d = tmp_path / "a b$HOME"
    d.mkdir()
    hook = d / "ok.py"
    hook.write_text("print('ok')\n", encoding="utf-8")
    assert _run(hook_command(hook), tmp_path).stdout.strip() == "ok"


def test_single_quote_in_path_is_refused(tmp_path):
    import pytest
    with pytest.raises(ValueError):
        hook_command(tmp_path / "it's.py")


def test_merge_writes_resilient_form_for_all_our_entries(tmp_path):
    assert merge(tmp_path)["ok"] is True
    for path in (settings_path(tmp_path), codex_settings_path(tmp_path)):
        data = json.loads(path.read_text(encoding="utf-8"))
        ours = [h["command"] for gs in data["hooks"].values() for g in gs for h in g["hooks"]
                if "/hooks/" in h["command"]]
        assert ours, path
        for cmd in ours:
            assert cmd.startswith("sh -c ") and "exit 0" in cmd and "|| true" not in cmd, cmd


def test_reinstall_converts_old_form_and_keeps_foreign(tmp_path):
    sp, cp = settings_path(tmp_path), codex_settings_path(tmp_path)
    sp.parent.mkdir(parents=True)
    cp.parent.mkdir(parents=True)
    foreign = {"type": "command", "command": 'python3 "$HOME/.config/x/other.py"', "timeout": 5}
    old = lambda f: {"type": "command", "command": f'python3 "{rh.ROOT}/hooks/{f}"', "timeout": 5}
    sp.write_text(json.dumps({"hooks": {
        "InstructionsLoaded": [{"hooks": [old("instructions_check.py")]}],
        "PreToolUse": [{"matcher": "Bash", "hooks": [old("no_hidden_agents.py"), old("noise_rewrite.py"), foreign]},
                       {"matcher": "Agent", "hooks": [old("no_named_subagents.py")]}],
    }}), encoding="utf-8")
    cp.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [old("no_hidden_agents.py"), foreign]}]}}),
                  encoding="utf-8")
    rep = merge(tmp_path)
    assert rep["ok"] is True and rep["already"] is False
    for path in (sp, cp):
        text = path.read_text(encoding="utf-8")
        assert f'python3 \\"{rh.ROOT}' not in text, "старая форма осталась"
        cmds = [h["command"] for gs in json.loads(text)["hooks"].values() for g in gs for h in g["hooks"]]
        assert foreign["command"] in cmds, "чужая запись тронута"
        assert sum("no_hidden_agents.py" in c for c in cmds) == 1, "дубликат"
    assert merge(tmp_path)["already"] is True


def test_reinstall_after_pull_removes_dangling_retired_resilient_entry(tmp_path):
    """Снятый хук, уже обёрнутый в устойчивую форму, тоже вычищается."""
    sp = settings_path(tmp_path)
    sp.parent.mkdir(parents=True)
    wrapped = {"type": "command", "command": hook_command(rh.ROOT / "hooks" / "worker_lane_contract.py")}
    sp.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "", "hooks": [wrapped]}]}}), encoding="utf-8")
    merge(tmp_path)
    assert "worker_lane_contract" not in sp.read_text(encoding="utf-8")


def test_git_hook_symlink_is_idempotent_and_does_not_clobber_foreign(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "install").mkdir(parents=True)
    (repo / "install" / "post-merge.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setattr(rh, "ROOT", repo)
    rep = rh.install_git_hook()
    assert rep["ok"] and not rep["already"]
    assert rh.install_git_hook()["already"] is True
    link = Path(rep["path"])
    link.unlink()
    link.write_text("#!/bin/sh\necho чужой\n", encoding="utf-8")
    assert rh.install_git_hook()["ok"] is False and "чужой" in link.read_text(encoding="utf-8")


def test_post_merge_runs_installer_only_in_main_checkout(tmp_path):
    """Сквозной: git pull --ff-only основной копии вызывает установщик; worktree - нет."""
    src = rh.ROOT / "install" / "post-merge.sh"
    up = tmp_path / "up"
    main = tmp_path / "main"
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(tmp_path)}
    def git(cwd, *a):
        subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, env=env)
    up.mkdir()
    git(up, "init", "-q", "-b", "main")
    (up / "install").mkdir()
    (up / "install" / "register_hook.py").write_text(
        "import pathlib,os\npathlib.Path(os.environ['HOME'],'ran-'+pathlib.Path(__file__).resolve().parents[1].name).write_text('x')\n",
        encoding="utf-8")
    (up / "f").write_text("1")
    git(up, "add", "-A"); git(up, "commit", "-qm", "1")
    subprocess.run(["git", "clone", "-q", str(up), str(main)], check=True, env=env)
    hook = main / ".git" / "hooks" / "post-merge"
    hook.symlink_to(src)
    wt = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "lane", str(wt))
    (up / "f").write_text("2")
    git(up, "commit", "-qam", "2")
    subprocess.run(["git", "-C", str(main), "pull", "-q", "--ff-only"], check=True, env=env)
    assert (tmp_path / "ran-main").exists(), "после pull установщик не вызван"
    git(wt, "merge", "-q", "--no-edit", "origin/main")
    assert not (tmp_path / "ran-wt").exists(), "в worktree установщик вызываться не должен"


def test_reinstall_keeps_foreign_hook_next_to_ours_in_instructions_group(tmp_path):
    sp = settings_path(tmp_path)
    sp.parent.mkdir(parents=True)
    foreign = {"type": "command", "command": "other-tool --check", "timeout": 5}
    old = {"type": "command", "command": f'python3 "{rh.ROOT}/hooks/instructions_check.py"', "timeout": 15}
    sp.write_text(json.dumps({"hooks": {"InstructionsLoaded": [{"hooks": [foreign, old]}]}}), encoding="utf-8")
    merge(tmp_path)
    group = json.loads(sp.read_text(encoding="utf-8"))["hooks"]["InstructionsLoaded"]
    cmds = [h["command"] for g in group for h in g["hooks"]]
    assert "other-tool --check" in cmds and sum("instructions_check.py" in c for c in cmds) == 1
    assert any(c.startswith("sh -c ") for c in cmds)


def _repo_with_installer(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "install").mkdir(parents=True)
    (repo / "install" / "post-merge.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    monkeypatch.setattr(rh, "ROOT", repo)
    return repo


def test_git_hook_does_not_replace_foreign_symlink(tmp_path, monkeypatch):
    repo = _repo_with_installer(tmp_path, monkeypatch)
    other = tmp_path / "other-tool" / "post-merge.sh"
    other.parent.mkdir()
    other.write_text("#!/bin/sh\n", encoding="utf-8")
    link = repo / ".git" / "hooks" / "post-merge"
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(other)
    assert rh.install_git_hook()["ok"] is False and link.resolve() == other.resolve()


def test_git_hook_refused_from_worktree(tmp_path, monkeypatch):
    repo = _repo_with_installer(tmp_path, monkeypatch)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "1"], check=True, env=env)
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "lane", str(wt)], check=True, env=env)
    monkeypatch.setattr(rh, "ROOT", wt)
    rep = rh.install_git_hook()
    assert rep["ok"] is False and "worktree" in rep["error"]
    assert not (repo / ".git" / "hooks" / "post-merge").exists()


def test_git_hook_does_not_replace_symlink_to_same_named_script_of_other_project(tmp_path, monkeypatch):
    repo = _repo_with_installer(tmp_path, monkeypatch)
    other = tmp_path / "other-project" / "install" / "post-merge.sh"
    other.parent.mkdir(parents=True)
    other.write_text("#!/bin/sh\n", encoding="utf-8")
    link = repo / ".git" / "hooks" / "post-merge"
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(other)
    assert rh.install_git_hook()["ok"] is False and link.resolve() == other.resolve()


def test_git_hook_installs_into_main_copy_with_space_in_path(tmp_path, monkeypatch):
    base = tmp_path / "main repo"
    base.mkdir()
    (base / "install").mkdir()
    (base / "install" / "post-merge.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main", str(base)], check=True)
    monkeypatch.setattr(rh, "ROOT", base)
    assert rh.install_git_hook()["ok"] is True
    assert (base / ".git" / "hooks" / "post-merge").is_symlink()


def test_git_hook_own_symlink_is_recognised(tmp_path, monkeypatch):
    repo = _repo_with_installer(tmp_path, monkeypatch)
    link = repo / ".git" / "hooks" / "post-merge"
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(repo / "install" / "post-merge.sh")
    assert rh.install_git_hook()["already"] is True
