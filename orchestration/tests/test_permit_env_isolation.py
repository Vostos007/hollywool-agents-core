"""Verify that CI memory reserves do not leak into nested tests.

The isolation fixture must reset both environment variables and values cached
by modules imported before fixture setup. The nested run loads that fixture
from the test checkout and writes only to a temporary directory."""
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

INNER = """\
import sys
sys.path.insert(0, {orch})
import hw_permit


def test_urgent_reserve_zeroed():
    assert hw_permit.URGENT_RESERVE_MB == 0, hw_permit.URGENT_RESERVE_MB
"""


def test_ci_reserve_does_not_leak_into_tests():
    assert "HW_PERMIT_RESERVE_MB" not in os.environ
    assert "HW_PERMIT_URGENT_RESERVE_MB" not in os.environ


def test_urgent_reserve_read_at_import_is_zeroed(tmp_path):
    """Наряд #700: вложенный pytest с переменной в окружении импортирует hw_permit на
    сборке, раньше фикстур, — фикстура обязана обнулить атрибут уже импортированной
    копии. До исправления там 4096. Файл теста лежит в tmp_path (чекаут может быть
    только для чтения, как в песочнице ревью), а фикстуры orchestration/tests/conftest.py
    подключаются плагином через -p."""
    target = tmp_path / "test_urgent_reserve_leak.py"
    target.write_text(INNER.format(orch=repr(str(REPO / "orchestration"))), encoding="utf-8")
    tests_dir = str(REPO / "orchestration" / "tests")
    env = dict(os.environ, HW_PERMIT_URGENT_RESERVE_MB="4096",
               PYTHONPATH=os.pathsep.join(filter(None, [tests_dir, str(REPO), os.environ.get("PYTHONPATH")])),
               PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "conftest",
         "--rootdir", str(tmp_path), str(target)],
        cwd=str(tmp_path), capture_output=True, text=True, env=env, timeout=600,
    )
    tail = (proc.stdout + proc.stderr)[-2000:]
    assert proc.returncode == 0, f"вложенный pytest: rc={proc.returncode}\n{tail}"
    assert "1 passed" in proc.stdout, proc.stdout[-2000:]
