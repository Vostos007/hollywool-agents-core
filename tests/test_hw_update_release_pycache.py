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
import shutil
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
        pyc = py.parent / "__pycache__" / f"{py.stem}.{sys.implementation.cache_tag}.pyc"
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


def test_the_environment_does_not_change_what_compiles(tmp_path, monkeypatch):
    """Подменный compileall.py в текущей папке или PYTHONPATH и чужое место .pyc не действуют."""
    tree, trap = tmp_path / "tree", tmp_path / "trap"
    tree.mkdir()
    trap.mkdir()
    (tree / "app.py").write_text("X = 1\n")
    (trap / "compileall.py").write_text("")
    monkeypatch.chdir(trap)
    monkeypatch.setenv("PYTHONPATH", str(trap))
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(tmp_path / "elsewhere"))
    _load_hw_update()._compile_release(tree)
    assert (tree / "__pycache__" / f"app.{sys.implementation.cache_tag}.pyc").is_file()


def test_a_file_that_does_not_compile_stops_the_update(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    module = _load_hw_update()
    monkeypatch.setattr(module, "failure_log", lambda step, result: f"{step}: {result.stdout}")
    (tmp_path / "bad.py").write_text("def broken(:\n")
    with pytest.raises(module.StepFail, match="compileall.*bad.py"):
        module._compile_release(tmp_path)


def test_hw_update_main_writes_no_bytecode(tmp_path):
    """Настоящий запуск из копии чекаута: orchestration импортирован, __pycache__ не появился."""
    (tmp_path / "bin").mkdir()
    shutil.copy2(HW_UPDATE, tmp_path / "bin" / "hw-update")
    shutil.copytree(REPO_ROOT / "orchestration", tmp_path / "orchestration",
                    ignore=shutil.ignore_patterns("__pycache__", "tests"))
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    done = subprocess.run([sys.executable, str(tmp_path / "bin" / "hw-update"), "--dry-run"],
                          env={**env, "HOME": str(tmp_path), "AGENTS_HOME": str(tmp_path / "live")},
                          capture_output=True, text=True, timeout=60)
    assert "запущено из" in done.stdout and "нет orchestration" not in done.stdout, done.stdout + done.stderr
    assert not list(tmp_path.rglob("__pycache__"))
