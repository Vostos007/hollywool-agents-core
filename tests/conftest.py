"""Test isolation for the hh suites (hollywool-agents #984).

On 17.12.2026 earlier tests in this package created 20 real GitHub issues
and wrote 53 fixture rows into the live ~/.local/state/hh/coordinator-inbox.jsonl.
Every test_hh_* test now runs with HOME and XDG_STATE_HOME inside tmp_path,
and `gh` on PATH is a fake that fails loudly (exit 99) and marks the call,
so a default Inbox or any subprocess gh call can never reach the real
GitHub or the live state dir. Other suites in tests/ run unchanged.

Not covered: module-scoped fixtures (pg16 in test_hh_ops_dispatch.py) run
before this autouse fixture, with the real HOME and PATH, and import-time
paths (hh_queue.DEFAULT_DB, opsrun.DEFAULT_CONFIG_PATH,
orchestrator.CLAUDE_PROJECTS) are resolved with the real HOME during test
collection. Today's tests pass explicit paths to those, so nothing reaches
the live system; this fixture guards function-level tests only.
"""
import os
import tempfile
from pathlib import Path

import pytest

FAKE_GH = """#!/bin/sh
printf 'gh blocked by tests/conftest.py: %s\\n' "$*" >> "$GH_GUARD_MARKER"
exit 99
"""


@pytest.fixture(autouse=True)
def hh_state_isolation(request, tmp_path, monkeypatch):
    # By file name: the module name depends on pytest's import mode.
    if not Path(request.module.__file__).name.startswith("test_hh"):
        yield
        return
    real_home = Path.home()
    home = tmp_path / "isolation-home"
    state = tmp_path / "isolation-state"
    home.mkdir()
    state.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    # The docker-based ops tests use the host's rootless docker context
    # (socket via XDG_RUNTIME_DIR); DOCKER_CONFIG points the docker CLI at
    # the real client config without exposing it through a writable symlink
    # under the fake HOME (a `docker login` in a test must not be able to
    # touch the real config.json). It isolates hh state and gh, not the
    # docker client setup.
    if (real_home / ".docker").exists():
        monkeypatch.setenv("DOCKER_CONFIG", str(real_home / ".docker"))
    monkeypatch.setenv("GH_GUARD_MARKER", str(tmp_path / "gh-guard.marker"))
    # A real browser launch in tests fails loudly: the site-checkout probe
    # script refuses to run when this guard is set (tests must never open a
    # browser or reach the network; 17.12 task hh-probe).
    monkeypatch.setenv("HH_SITE_CHECKOUT_DISABLED", "tests")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "gh"
    fake.write_text(FAKE_GH, encoding="utf-8")
    fake.chmod(0o755)
    # 20-21.12.2026: test runs published their own hook trees into the shipped
    # runtime root and pruned the live listener's one. Only
    # roots under the system temp dir are writable from a test.
    from tools.hh import work_runtime

    real_publish = work_runtime.publish
    temp_root = Path(tempfile.gettempdir()).resolve()

    def guarded_publish(runtime_root, source_root):
        root = Path(runtime_root).resolve()
        if not (root.is_relative_to(temp_root) or root.is_relative_to(tmp_path.resolve())):
            raise AssertionError(f"test tried to publish a work runtime into {root}")
        return real_publish(runtime_root, source_root)

    monkeypatch.setattr(work_runtime, "publish", guarded_publish)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    yield
