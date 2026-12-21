"""Наблюдатель прав файлов состояния плагинов Claude (claude-plugins-mode.*).

Claude Code переписывает known_marketplaces.json и installed_plugins.json
с umask запустившего процесса (у части лаунчеров 0002). Юниты ставит
координатор через install/install_claude_plugins_mode.sh; здесь
проверяется разметка юнитов и поведение скрипта-фиксера на временном
каталоге: снимаем запись группы только с двух обычных файлов
владельца, симлинки и соседей не трогаем.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
UNITS = REPO / "orchestration" / "systemd-user"
SCRIPT = REPO / "tools" / "claude-plugins-mode.sh"
INSTALL = REPO / "install" / "install_claude_plugins_mode.sh"


def test_unit_shapes():
    """Юниты следят ровно за двумя файлами, сервис — oneshot со своим UMask."""
    path_unit = (UNITS / "claude-plugins-mode.path").read_text(encoding="utf-8")
    service = (UNITS / "claude-plugins-mode.service").read_text(encoding="utf-8")
    changed = [line for line in path_unit.splitlines() if line.startswith("PathChanged=")]
    assert len(changed) == 2
    assert any(line.endswith("%h/.claude/plugins/known_marketplaces.json") for line in changed)
    assert any(line.endswith("%h/.claude/plugins/installed_plugins.json") for line in changed)
    assert "Unit=claude-plugins-mode.service" in path_unit
    assert "Type=oneshot" in service and "UMask=0077" in service
    exec_start = next(line for line in service.splitlines() if line.startswith("ExecStart="))
    assert exec_start == "ExecStart=%h/.local/bin/claude-plugins-mode"
    assert os.access(SCRIPT, os.X_OK) and os.access(INSTALL, os.X_OK)
    install = INSTALL.read_text(encoding="utf-8")
    assert "install -m 0600" in install  # юниты не читаются чужими
    assert "daemon-reload" in install and "enable --now claude-plugins-mode.path" in install


def _user_runtime_dir() -> bool:
    """systemd-analyze --user verify нужен каталог выполнения пользовательского
    менеджера (XDG_RUNTIME_DIR); на раннере CI без пользовательской сессии его нет."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return bool(runtime) and os.path.isdir(runtime)


def run_fixer(plugins: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPT), str(plugins)],
                          capture_output=True, text=True)


def test_fixer_tightens_only_the_two_state_files(tmp_path):
    """664 у обоих файлов состояния сужается до 644; сосед и личный файл целы."""
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    modes = {}
    for name in ("known_marketplaces.json", "installed_plugins.json"):
        path = plugins / name
        path.write_text("{}", encoding="utf-8")
        path.chmod(0o664)
        modes[name] = path
    other = plugins / "settings.json"
    other.write_text("{}", encoding="utf-8")
    other.chmod(0o664)
    private = plugins / "unrelated.json"
    private.write_text("{}", encoding="utf-8")
    private.chmod(0o600)
    result = run_fixer(plugins)
    assert result.returncode == 0, result.stderr
    for path in modes.values():
        assert path.stat().st_mode & 0o777 == 0o644
    assert other.stat().st_mode & 0o777 == 0o664
    assert private.stat().st_mode & 0o777 == 0o600


def test_fixer_skips_symlink(tmp_path):
    """Симлинк с именем файла состояния не трогаем — и его цель тоже."""
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    target = tmp_path / "outside.json"
    target.write_text("{}", encoding="utf-8")
    target.chmod(0o664)
    (plugins / "known_marketplaces.json").symlink_to(target)
    other = plugins / "installed_plugins.json"
    other.write_text("{}", encoding="utf-8")
    other.chmod(0o664)
    result = run_fixer(plugins)
    assert result.returncode == 0, result.stderr
    assert (plugins / "known_marketplaces.json").is_symlink()
    assert target.stat().st_mode & 0o777 == 0o664  # симлинк не разыменовали
    assert other.stat().st_mode & 0o777 == 0o644   # обычный файл рядом поправили


def test_fixer_without_argument_uses_home(monkeypatch, tmp_path):
    """Без аргумента скрипт берёт $HOME/.claude/plugins (путь юнита по умолчанию)."""
    home = tmp_path / "home"
    plugins = home / ".claude" / "plugins"
    plugins.mkdir(parents=True)
    known = plugins / "known_marketplaces.json"
    known.write_text("{}", encoding="utf-8")
    known.chmod(0o664)
    monkeypatch.setenv("HOME", str(home))
    result = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert known.stat().st_mode & 0o777 == 0o644


def test_fixer_leaves_world_writable_for_hw_update(tmp_path):
    """Запись для остальных — сигнал возможной подмены: сторож его не скрывает,
    файл остаётся как есть, и hw-update по-прежнему его отклоняет."""
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    known = plugins / "known_marketplaces.json"
    known.write_text("{}", encoding="utf-8")
    known.chmod(0o666)
    installed = plugins / "installed_plugins.json"
    installed.write_text("{}", encoding="utf-8")
    installed.chmod(0o646)
    result = run_fixer(plugins)
    assert result.returncode == 0, result.stderr
    assert known.stat().st_mode & 0o777 == 0o666
    assert installed.stat().st_mode & 0o777 == 0o646


def test_fixer_skips_hard_link(tmp_path):
    """Файл с несколькими жёсткими ссылками не трогаем: права общего inode
    сменились бы и у другого имени."""
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    known = plugins / "known_marketplaces.json"
    known.write_text("{}", encoding="utf-8")
    known.chmod(0o664)
    outside = tmp_path / "outside-name"
    os.link(known, outside)
    result = run_fixer(plugins)
    assert result.returncode == 0, result.stderr
    assert outside.stat().st_mode & 0o777 == 0o664


def test_fixer_skips_shared_primary_group(tmp_path):
    """Если у первичной группы есть другой участник, сторож права не трогает:
    hw-update по-прежнему отклоняет файл, сигнал не скрыт."""
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    known = plugins / "known_marketplaces.json"
    known.write_text("{}", encoding="utf-8")
    known.chmod(0o664)
    fake = tmp_path / "bin"
    fake.mkdir()
    gid = os.getgid()
    getent = fake / "getent"
    getent.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = group ]; then echo "g:x:{gid}:alice"; else echo "alice:x:{os.getuid() + 1}:{gid}::/nonexistent:/bin/false"; fi\n',
        encoding="utf-8")
    getent.chmod(0o700)
    env = dict(os.environ, PATH=f"{fake}:{os.environ['PATH']}")
    result = subprocess.run(["bash", str(SCRIPT), str(plugins)],
                            capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stderr
    assert "не личная" in result.stderr
    assert known.stat().st_mode & 0o777 == 0o664
