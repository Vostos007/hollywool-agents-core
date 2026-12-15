"""Regression for a full CI run when the first test slot is occupied."""
import fcntl
import importlib.util
import os
import runpy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_full_ci_run_uses_another_free_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("HW_PERMIT_SLOTS_TESTS", "3")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/agents")
    monkeypatch.setenv("GITHUB_RUN_ID", "2")
    monkeypatch.delenv("HW_PERMIT_HELD", raising=False)
    # Переменные плагина наблюдения (аудит П10) — от обрамляющего полного набора CI: скрипт их не трогает,
    # но и наследовать их этой проверке незачем.
    monkeypatch.delenv("TEST_SELECT_FAILED", raising=False)
    monkeypatch.delenv("TEST_SELECT_REPORT", raising=False)
    spec = importlib.util.spec_from_file_location("hw_permit", ROOT / "orchestration/hw_permit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setitem(sys.modules, "hw_permit", module)
    monkeypatch.setattr(module, "resources", lambda kind: {
        "mem_ok": True, "cpu_ok": True, "load_ok": True,
        "load1": 0, "cores": 1, "available_mb": 10000, "cpu_psi": 0,
    })
    module.SLOT_DIR.mkdir(parents=True)
    fd = os.open(module._slot_path("tests", 0), os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)

    def fake_run(kind, cmd, timeout_s, stats=None):  # stats: замер времени шага (#650)
        permit, index = module.acquire(kind, cmd, timeout_s=0.05, sleep=lambda _: None)
        try:
            assert index == 1
        finally:
            module.release(kind, index, permit)
        return 0, False

    monkeypatch.setattr(module, "run_result", fake_run)
    try:
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(ROOT / ".github/checks/run_tests.py"))
        assert exc.value.code == 0
    finally:
        os.close(fd)
