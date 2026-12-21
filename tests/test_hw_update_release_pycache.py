"""Issue 918, круг 2: релиз собирается с готовым байткодом под umask 022.

Given/When/Then: `hw-update` собирает релиз из `git archive`; помимо лаунчеров
bin/ в релиз заходят и другие точки входа (дочерние процессы вроде
health_page → notes_debt, хуки и команды плагинов AGY/Claude, роли Codex,
загрузка модулей через spec.loader.exec_module), и любая из них под umask 002
пишет group-writable `__pycache__`, после чего `trusted_binary` блокирует
обновления. Поэтому extract_release компилирует всё дерево заранее под umask 022,
`RELEASE_SHA` получает 0644, и Python при любом umask находит валидный .pyc
и ничего не дописывает в релиз.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HW_UPDATE = REPO_ROOT / "bin" / "hw-update"


def _load_hw_update():
    loader = importlib.machinery.SourceFileLoader("hw_update_pycache", str(HW_UPDATE))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return result.stdout.strip()


@pytest.fixture
def release(tmp_path, monkeypatch):
    """Маленький git-репозиторий и релиз из него, собранный extract_release
    так, как запускают hw-update у части лаунчеров — под umask 002."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))  # без профилей AGY/Codex — _native_links пуст
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "app_mod.py").write_text("APP_VALUE = 918\n")
    (repo / "app_pkg").mkdir()
    (repo / "app_pkg" / "__init__.py").write_text("from . import inner\n")
    (repo / "app_pkg" / "inner.py").write_text("INNER_VALUE = 44\n")
    hw_run = repo / "bin" / "hw-run"
    hw_run.parent.mkdir()
    hw_run.write_text("#!/usr/bin/env python3\nimport sys\n"
                      "if '--help' in sys.argv:\n    print('usage: hw-run')\n    raise SystemExit(0)\n")
    hw_run.chmod(0o755)
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init")
    head = _git(repo, "rev-parse", "HEAD")
    updater = _load_hw_update().Updater(repo)
    new_release = tmp_path / "releases" / f"hw-run-release-{head[:8]}"
    old_umask = os.umask(0o002)
    try:
        updater.extract_release(head, new_release)
    finally:
        os.umask(old_umask)
    return new_release


def _snapshot(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


def _assert_no_group_writable(root: Path) -> None:
    for path in (root, *root.rglob("*")):
        mode = path.lstat().st_mode
        assert not mode & 0o022, f"{path}: {stat.filemode(mode)} — group/other-writable в релизе"


def test_release_is_fully_compiled_with_safe_modes(release):
    for py in sorted(release.rglob("*.py")):
        pyc = Path(importlib.util.cache_from_source(py))
        assert pyc.is_file(), f"нет байткода ({sys.implementation.cache_tag}) для {py}"
    _assert_no_group_writable(release)


def test_import_under_umask_002_writes_nothing(release, tmp_path):
    before = _snapshot(release)
    script = ("import sys; sys.path.insert(0, {!r}); "
              "import app_mod; import app_pkg.inner; "
              "assert app_mod.APP_VALUE == 918 and app_pkg.inner.INNER_VALUE == 44").format(str(release))
    result = subprocess.run([sys.executable, "-c", script], cwd=str(tmp_path),
                            capture_output=True, text=True,
                            preexec_fn=lambda: os.umask(0o002))
    assert result.returncode == 0, result.stderr
    assert _snapshot(release) == before, "импорт с umask 002 дописал файлы в релиз"
    _assert_no_group_writable(release)


def test_hw_update_main_disables_bytecode_before_syspath():
    src = HW_UPDATE.read_text(encoding="utf-8")
    main_src = src.split("def main(", 1)[1].split("\ndef ", 1)[0]
    assert "sys.dont_write_bytecode = True" in main_src
    assert main_src.index("sys.dont_write_bytecode = True") < main_src.index("sys.path.insert")
