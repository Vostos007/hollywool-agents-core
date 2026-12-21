"""bin/hw-home: отметка живой папки — единственный источник истины (наряд 29.10).

Всё на временном HOME и временных чекаутах: настоящий HOME, ~/.local/bin,
~/.config/hollywool-agents и ~/.claude тесты не трогают. hw-update из чужого
чекаута гоняется по-настоящему, но со сторожем вперёд и bootstrap подменён.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path

from orchestration import agents_home

REPO = Path(__file__).resolve().parents[2]
CLI = REPO / "orchestration" / "agents_home.py"
WRAPPER = REPO / "bin" / "hw-home"
HW_UPDATE = REPO / "bin" / "hw-update"
AGENTS_HOME_PY = REPO / "orchestration" / "agents_home.py"

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def make_checkout(path: Path) -> Path:
    (path / "orchestration").mkdir(parents=True)
    (path / ".git").mkdir()
    (path / "hooks").mkdir()
    (path / "bin").mkdir()
    for name in ("hw-update", "hw-run", "hw-home"):
        (path / "bin" / name).write_text("#!/bin/sh\n", encoding="utf-8")
    (path / "install").mkdir()
    (path / "install" / "bootstrap.sh").write_text("# fixture\n", encoding="utf-8")
    (path / "orchestration" / "agents_home.py").write_text("# fixture\n", encoding="utf-8")
    return path


def test_set_accepts_unrelated_writable_files_without_running_programs(tmp_path, monkeypatch):
    root = make_checkout(tmp_path / "checkout")
    (root / "unrelated").write_text("data")
    (root / "unrelated").chmod(0o666)
    monkeypatch.setattr(agents_home.os, "walk", lambda *a, **k: (_ for _ in ()).throw(AssertionError("walk")))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("program")))
    assert agents_home._ensure_our_checkout(root) == root


def git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], env={**os.environ, **GIT_ENV},
                   check=True, capture_output=True, text=True)


def committed_checkout(path: Path) -> Path:
    make_checkout(path)
    git(path, "init")
    git(path, "add", "-A")
    git(path, "commit", "-m", "init")
    return path


def install(home: Path, rel: str, target: Path) -> Path:
    link = home / rel
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    return link


def set_marker(home: Path, target: Path) -> Path:
    marker = home / ".config" / "hollywool-agents" / "home"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.symlink_to(target)
    return marker


def run_cli(home: Path, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "AGENTS_HOME"}
    env["HOME"] = str(home)
    return subprocess.run([sys.executable, str(CLI), *args], env=env,
                          capture_output=True, text=True)


# --- check -------------------------------------------------------------------

def test_check_all_in_one_folder_exits_zero(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    set_marker(home, a)
    install(home, ".local/bin/hw-update", a / "bin" / "hw-update")
    install(home, ".local/bin/hw-home", a / "bin" / "hw-home")
    result = run_cli(home, "check")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"одна папка: {a}" in result.stdout
    assert f".local/bin/hw-update -> {a / 'bin' / 'hw-update'}" in result.stdout


def test_check_rejects_wrong_file_inside_live_checkout(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    (a / "bin" / "hw-ops").write_text("ops")
    (a / "bin" / "hw-permit").write_text("permit")
    home = tmp_path / "home"
    set_marker(home, a)
    install(home, ".local/bin/hw-update", a / "bin" / "hw-update")
    install(home, ".local/bin/hw-ops", a / "bin" / "hw-permit")
    install(home, ".local/bin/hw-permit", a / "bin" / "hw-permit")
    result = run_cli(home, "check")
    assert result.returncode == 1
    assert "расхождения" in result.stdout and "hw-ops" in result.stdout


def test_check_divergence_lists_both_paths_and_one_command(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    b = make_checkout(tmp_path / "agents-b")
    home = tmp_path / "home"
    set_marker(home, b)
    install(home, ".local/bin/hw-update", a / "bin" / "hw-update")
    result = run_cli(home, "check")
    assert result.returncode == 1, result.stdout
    out = result.stdout
    assert str(a) in out and str(b) in out
    assert out.count("исправление одной командой:") == 1
    assert f"{b}/bin/hw-update" in out
    assert f"ADOPT_LINKS=1 {b}/bin/hw-update" in out


def test_third_checkout_neither_marker_nor_link_changes_nothing(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    make_checkout(tmp_path / "agents-c")
    home = tmp_path / "home"
    set_marker(home, a)
    install(home, ".local/bin/hw-update", a / "bin" / "hw-update")
    install(home, ".local/bin/hw-home", a / "bin" / "hw-home")
    result = run_cli(home, "check")
    assert result.returncode == 0, result.stdout + result.stderr


def test_hw_update_from_third_checkout_refuses_with_both_paths(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    c = make_checkout(tmp_path / "agents-c")
    shutil.copy2(AGENTS_HOME_PY, c / "orchestration" / "agents_home.py")
    shutil.copy2(HW_UPDATE, c / "bin" / "hw-update")
    home = tmp_path / "home"
    set_marker(home, a)
    install(home, ".local/bin/hw-run", a / "bin" / "hw-update")
    env = {k: v for k, v in os.environ.items() if k != "AGENTS_HOME"}
    env.update(HOME=str(home), HW_UPDATE_BOOTSTRAP="/bin/true",
               HW_RUN_LINK=str(home / ".local/bin/hw-run"),
               HW_RUN_RELEASES=str(tmp_path / "releases"))
    (tmp_path / "releases").mkdir()
    result = subprocess.run([sys.executable, str(c / "bin" / "hw-update")], env=env,
                            capture_output=True, text=True)
    assert result.returncode == 2
    assert "живая папка по отметке" in result.stdout and str(a) in result.stdout
    assert "запущено из" in result.stdout and str(c) in result.stdout
    assert "hw-home set" in result.stdout


def test_check_missing_marker(tmp_path):
    result = run_cli(tmp_path / "home", "check")
    assert result.returncode == 1
    assert "нет отметки" in result.stderr
    assert "Traceback" not in result.stderr + result.stdout


def test_check_broken_marker(tmp_path):
    home = tmp_path / "home"
    marker = set_marker(home, tmp_path / "нет-такого")
    result = run_cli(home, "check")
    assert result.returncode == 1
    assert "битая" in result.stderr
    assert str(marker) in result.stderr
    assert "Traceback" not in result.stderr + result.stdout


def test_check_marker_to_non_checkout(tmp_path):
    home = tmp_path / "home"
    plain = tmp_path / "не-чекаут"
    plain.mkdir()
    set_marker(home, plain)
    result = run_cli(home, "check")
    assert result.returncode == 1
    assert "не в чекаут hollywool-agents" in result.stderr
    assert "Traceback" not in result.stderr + result.stdout


def test_hook_root_in_foreign_checkout_is_reported(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    b = make_checkout(tmp_path / "Dev" / "agents-b")
    home = tmp_path / "home"
    set_marker(home, a)
    install(home, ".local/bin/hw-update", a / "bin" / "hw-update")
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    guard = b / "hooks" / "no_hidden_agents.py"
    guard.write_text("# хук\n", encoding="utf-8")
    command = f"sh -c 'x' hw-hook '{guard}'"
    settings.write_text(json.dumps(
        {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]}}),
        encoding="utf-8")
    result = run_cli(home, "check")
    assert result.returncode == 1
    assert "хуки" in result.stdout and str(b) in result.stdout
    assert command not in result.stdout  # содержимое команд не печатается


# --- set ---------------------------------------------------------------------

def test_set_moves_marker_prints_rollback_leaves_links(tmp_path):
    b = committed_checkout(tmp_path / "agents-b")
    a = committed_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    set_marker(home, b)
    hw_update = install(home, ".local/bin/hw-update", b / "bin" / "hw-update")
    result = run_cli(home, "set", str(a))
    assert result.returncode == 0, result.stdout + result.stderr
    assert os.readlink(home / ".config" / "hollywool-agents" / "home") == str(a)
    assert f"hw-home set {b}" in result.stdout
    assert os.readlink(hw_update) == str(b / "bin" / "hw-update")  # ссылки не перевязаны


def test_set_refuses_missing_or_symlinked_required_files(tmp_path):
    b = committed_checkout(tmp_path / "agents-b")
    a = committed_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    marker = set_marker(home, b)
    for rel in ("bin/hw-update", "orchestration/agents_home.py"):
        path = a / rel
        path.unlink()
        result = run_cli(home, "set", str(a))
        assert result.returncode == 1 and rel in result.stderr
        path.symlink_to(b / rel)
        result = run_cli(home, "set", str(a))
        assert result.returncode == 1 and rel in result.stderr
        path.unlink()
        path.write_text("fixture\n")
    assert os.readlink(marker) == str(b)


def test_set_refuses_non_checkout(tmp_path):
    a = committed_checkout(tmp_path / "agents-a")
    plain = tmp_path / "не-чекаут"
    plain.mkdir()
    home = tmp_path / "home"
    marker = set_marker(home, a)
    result = run_cli(home, "set", str(plain))
    assert result.returncode == 1
    assert "не чекаут hollywool-agents" in result.stderr
    assert os.readlink(marker) == str(a)


def test_set_refuses_regular_file_at_marker_and_keeps_it(tmp_path):
    b = committed_checkout(tmp_path / "agents-b")
    a = committed_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    set_marker(home, b)
    marker = home / ".config" / "hollywool-agents" / "home"
    marker.unlink()
    marker.write_text("заметки владельца\n", encoding="utf-8")
    result = run_cli(home, "set", str(a))
    assert result.returncode == 1
    assert "не симлинк" in result.stderr
    assert marker.read_text(encoding="utf-8") == "заметки владельца\n"  # файл и содержимое на месте


def test_bin_wrapper_behaves_like_cli(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    set_marker(home, a)
    install(home, ".local/bin/hw-update", a / "bin" / "hw-update")
    env = {k: v for k, v in os.environ.items() if k != "AGENTS_HOME"}
    env["HOME"] = str(home)
    install(home, ".local/bin/hw-home", a / "bin" / "hw-home")
    result = subprocess.run([str(WRAPPER), "check"], env=env,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"одна папка: {a}" in result.stdout


# --- set: доверие до любого git (круг prev-rev, находка 1) ---------


def test_set_does_not_execute_git_config_commands(tmp_path):
    b = committed_checkout(tmp_path / "agents-b")
    a = committed_checkout(tmp_path / "agents-a")
    tracked = a / "tracked"
    tracked.write_text("before\n")
    git(a, "add", "tracked")
    git(a, "commit", "-m", "track")
    tracked.write_text("changed\n")
    (a / ".gitattributes").write_text("tracked filter=x\n")
    clean, process, monitor, included = [tmp_path / name for name in
                                          ("clean", "process", "monitor", "include")]
    config = a / ".git" / "config"
    with config.open("a") as f:
        f.write(f'\n[filter "x"]\n clean = touch {clean}\n process = touch {process}\n'
                f'[core]\n fsmonitor = touch {monitor}\n[include]\n path = {a / "extra-config"}\n')
    (a / "extra-config").write_text(f'[filter "x"]\n clean = touch {included}\n')
    home = tmp_path / "home"
    set_marker(home, b)
    result = run_cli(home, "set", str(a))
    assert result.returncode == 0, result.stdout + result.stderr
    assert not any(path.exists() for path in (clean, process, monitor, included))


# --- set: в отметке realpath, псевдоним не закрепляется (находка 2) ------------


# --- set: строка отката исполняется (находка 5) --------------------------------


def _run_printed_rollback(home: Path, stdout: str) -> subprocess.CompletedProcess:
    rollback = next(line for line in stdout.splitlines()
                    if line.startswith("откат: hw-home set"))
    command = shlex.split(rollback.removeprefix("откат: "))
    assert command[:2] == ["hw-home", "set"]
    env = {k: v for k, v in os.environ.items() if k != "AGENTS_HOME"}
    env["HOME"] = str(home)
    return subprocess.run([sys.executable, str(CLI), *command[1:]], env=env,
                          capture_output=True, text=True)


def test_set_rollback_executes_for_relative_old_marker(tmp_path):
    b = committed_checkout(tmp_path / "agents-b")
    a = committed_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    marker = set_marker(home, b)
    marker.unlink()
    marker.symlink_to("../../../agents-b")  # относительная отметка на b
    result = run_cli(home, "set", str(a))
    assert result.returncode == 0, result.stdout + result.stderr
    undo = _run_printed_rollback(home, result.stdout)
    assert undo.returncode == 0, undo.stdout + undo.stderr
    assert os.readlink(marker) == str(b)


def test_set_rollback_executes_for_old_marker_with_space(tmp_path):
    b = committed_checkout(tmp_path / "agents-b")
    old = committed_checkout(tmp_path / "agents старая")
    home = tmp_path / "home"
    set_marker(home, old)
    result = run_cli(home, "set", str(b))
    assert result.returncode == 0, result.stdout + result.stderr
    rollback = next(line for line in result.stdout.splitlines()
                    if line.startswith("откат: hw-home set"))
    assert shlex.split(rollback.removeprefix("откат: "))[2] == str(old)  # путь целиком
    undo = _run_printed_rollback(home, result.stdout)
    assert undo.returncode == 0, undo.stdout + undo.stderr
    assert os.readlink(home / ".config" / "hollywool-agents" / "home") == str(old)


# --- check: хуки (находка 4) ---------------------------------------------------


def _with_settings(home: Path, command: str) -> None:
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(
        {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]}}),
        encoding="utf-8")


def test_hook_root_outside_dev_is_reported(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    b = make_checkout(tmp_path / "opt" / "agents-b")  # наш чекаут вне Dev
    home = tmp_path / "home"
    set_marker(home, a)
    install(home, ".local/bin/hw-update", a / "bin" / "hw-update")
    _with_settings(home, f"python3 {b}/hooks/no_hidden_agents.py")
    result = run_cli(home, "check")
    assert result.returncode == 1
    assert "хуки" in result.stdout and str(b) in result.stdout


def test_hook_path_with_spaces_keeps_whole_root(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    b = make_checkout(tmp_path / "agents с пробелом")
    home = tmp_path / "home"
    set_marker(home, a)
    install(home, ".local/bin/hw-update", a / "bin" / "hw-update")
    _with_settings(home, f"python3 '{b}/hooks/no_hidden_agents.py'")
    result = run_cli(home, "check")
    assert result.returncode == 1
    assert str(b) in result.stdout  # корень целиком, с пробелом


def test_hook_url_credentials_not_leaked(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    set_marker(home, a)
    install(home, ".local/bin/hw-update", a / "bin" / "hw-update")
    install(home, ".local/bin/hw-home", a / "bin" / "hw-home")
    _with_settings(home, "git clone https://alice:demo@example.invalid/Dev/x")
    result = run_cli(home, "check")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "alice" not in result.stdout and "alice" not in result.stderr
    assert "demo" not in result.stdout and "demo" not in result.stderr


def test_hook_unparseable_command_is_marked_without_printing(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    set_marker(home, a)
    install(home, ".local/bin/hw-update", a / "bin" / "hw-update")
    _with_settings(home, "sh -c 'незакрытая кавычка")
    result = run_cli(home, "check")
    assert result.returncode == 1
    assert "не разобрано" in result.stdout
    assert "незакрытая" not in result.stdout + result.stderr


# --- check: недоверенный settings.json (находка 6) ------------------------------


def test_check_settings_top_level_list_is_refused(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    set_marker(home, a)
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text("[]", encoding="utf-8")
    result = run_cli(home, "check")
    assert result.returncode == 1
    assert "settings.json не читается" in result.stderr
    assert "Traceback" not in result.stderr + result.stdout


def test_check_settings_fifo_is_refused(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    set_marker(home, a)
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(settings)
    signal.alarm(60)  # страховка: чтение не должно блокаться
    try:
        result = run_cli(home, "check")
    finally:
        signal.alarm(0)
    assert result.returncode == 1
    assert "settings.json не читается" in result.stderr
    assert "Traceback" not in result.stderr + result.stdout


def test_check_settings_symlink_is_refused(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    set_marker(home, a)
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "снаружи.json"
    outside.write_text("{}", encoding="utf-8")
    settings.symlink_to(outside)
    result = run_cli(home, "check")
    assert result.returncode == 1
    assert "settings.json не читается" in result.stderr
    assert "Traceback" not in result.stderr + result.stdout


def test_check_settings_over_one_megabyte_is_refused(tmp_path):
    a = make_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    set_marker(home, a)
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"hooks": {}, "pad": "x" * (1024 * 1024 + 10)}),
                        encoding="utf-8")
    result = run_cli(home, "check")
    assert result.returncode == 1
    assert "settings.json не читается" in result.stderr
    assert "Traceback" not in result.stderr + result.stdout


# --- set: каталог отметки приватный и доверенный (находка 7) --------------------


def test_set_creates_marker_directory_private(tmp_path):
    a = committed_checkout(tmp_path / "agents-a")
    home = tmp_path / "свежий-home"  # .config ещё нет
    result = run_cli(home, "set", str(a))
    assert result.returncode == 0, result.stdout + result.stderr
    for part in (home, home / ".config", home / ".config" / "hollywool-agents"):
        assert stat.S_IMODE(os.stat(part).st_mode) & 0o077 == 0, str(part)


def test_set_refuses_world_writable_marker_dir(tmp_path):
    a = committed_checkout(tmp_path / "agents-a")
    home = tmp_path / "home"
    marker_dir = home / ".config" / "hollywool-agents"
    marker_dir.mkdir(parents=True)
    marker_dir.chmod(0o777)
    result = run_cli(home, "set", str(a))
    assert result.returncode == 1
    assert "недоверенный" in result.stderr
    assert not (marker_dir / "home").is_symlink()  # отметка не создана
