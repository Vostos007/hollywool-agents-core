"""Work turns: isolated handoff/runtime paths, publish, preflight, staff/owner texts."""
import json
import os
import pwd
import shutil
import types
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_hh_listener import FakePoster
from tests.test_hh_ticket import INTAKE, REPO, FakeGh, admitted_store, create
from tests.test_hh_workrun import (
    WORK_CLAUDE_BIN,
    FakeLauncher,
    MarkerProbeRunner,
    fake_worker_user,
    make_dispatcher,
    ok_turn,
)
from tools.hh import deny_hook, orchestrator, routing, work_runtime, workrun


def _probe_root(tmp_path: Path) -> Path:
    root = tmp_path / "handoff-probe"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _runtime_expectations(tmp_path, *, hook: Path, claude: Path) -> workrun.RuntimeExpectations:
    return workrun.RuntimeExpectations(
        hook_path=hook, claude_bin=claude, handoff_root=_probe_root(tmp_path),
    )


def write_routes(tmp_path, body):
    path = tmp_path / "routes.toml"
    path.write_text('[channels]\nC1 = "general"\n' + body, encoding="utf-8")
    return path


@pytest.mark.parametrize("key,value", [
    ("handoff_root", "relative/path"),
    ("handoff_root", "tmp/inside"),
    ("runtime_root", "work-runtime"),
])
def test_given_bad_work_root_when_loaded_then_error(tmp_path, key, value):
    path = write_routes(
        tmp_path,
        f'[work]\nrepos = ["alice/demo"]\nworker_user = "hh-support"\n'
        f'claude_bin = "{WORK_CLAUDE_BIN}"\n{key} = "{value}"\n',
    )
    with pytest.raises(ValueError, match=key):
        routing.load_routes(path)


def test_given_roots_outside_home_when_validated_then_ok(tmp_path):
    routes = routing.load_routes(write_routes(
        tmp_path,
        '[work]\nrepos = ["alice/demo"]\nworker_user = "hh-support"\n'
        f'claude_bin = "{WORK_CLAUDE_BIN}"\n'
        'handoff_root = "/example/workruns"\nruntime_root = "/example/runtime"\n',
    ))
    listener_home = tmp_path / "orca-home"
    listener_home.mkdir()
    routing.validate_work_layout(routes, listener_home)
    assert routing.work_handoff_root(routes, listener_home) == Path("/example/workruns")
    assert routing.work_runtime_root(routes) == Path("/example/runtime")



def test_given_root_inside_listener_home_when_validated_then_error(tmp_path):
    routes = routing.load_routes(write_routes(
        tmp_path,
        f'[work]\nrepos = ["alice/demo"]\nworker_user = "hh-support"\n'
        f'claude_bin = "{WORK_CLAUDE_BIN}"\n'
        f'handoff_root = "{tmp_path}/hh-workruns"\n'
        f'runtime_root = "{tmp_path}/hh-runtime"\n',
    ))
    with pytest.raises(ValueError, match="вне HOME"):
        routing.validate_work_layout(routes, tmp_path)


def test_runtime_publish_atomic_idempotent_worker_unwritable(tmp_path):
    source = tmp_path / "source"
    for rel in work_runtime._RUNTIME_FILES:
        dest = source / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(f"payload:{rel}\n", encoding="utf-8")
    root = tmp_path / "runtime"
    old_mask = os.umask(0o077)
    try:
        first = work_runtime.publish(root, source)
        second = work_runtime.publish(root, source)
    finally:
        os.umask(old_mask)
    assert first == second
    assert (root / "current").resolve() == first
    assert stat.S_IMODE(root.stat().st_mode) == 0o755
    assert stat.S_IMODE((root / "releases").stat().st_mode) == 0o755
    mode = stat.S_IMODE((first / "tools" / "hh" / "deny_hook.py").stat().st_mode)
    assert mode == 0o644
    assert stat.S_IMODE(first.stat().st_mode) == 0o755


def test_runtime_prune_tolerates_stat_race_during_sort(tmp_path, monkeypatch):
    source = tmp_path / "source"
    for rel in work_runtime._RUNTIME_FILES:
        dest = source / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("x\n", encoding="utf-8")
    root = tmp_path / "runtime"
    work_runtime.publish(root, source)
    releases = root / "releases"
    victims = list(releases.iterdir())
    real_stat = Path.stat

    def racing_stat(self, *args, **kwargs):
        if self in victims:
            raise FileNotFoundError(self)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", racing_stat)
    work_runtime._prune_releases(releases, keep_besides_current=0)


def test_runtime_prune_ignores_concurrent_removal(tmp_path):
    source = tmp_path / "source"
    for rel in work_runtime._RUNTIME_FILES:
        dest = source / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("x\n", encoding="utf-8")
    root = tmp_path / "runtime"
    work_runtime.publish(root, source)
    releases = root / "releases"
    for path in list(releases.iterdir()):
        shutil.rmtree(path, ignore_errors=True)
    work_runtime._prune_releases(releases, keep_besides_current=0)
    work_runtime.publish(root, source)
    assert (root / "current").is_symlink()


class RuntimeMarkerProbe(MarkerProbeRunner):
    """Marker probes plus readable python, hook, claude for runtime preflight."""

    def __init__(self, *, hook: Path, claude: Path):
        super().__init__()
        self.hook = hook
        self.claude = claude
        self._hook_runs = 0

    def run(self, argv, *, timeout, cancel=None, env=None, stdin=None, output_limit=None):
        if str(self.hook) in argv and "--authority" in argv:
            from tools.hh.deny_hook import deny_decision

            self._hook_runs += 1
            payload = stdin.decode() if isinstance(stdin, bytes) else ""
            if payload == workrun.RUNTIME_HOOK_DENY_STDIN:
                out = deny_decision()
            else:
                out = "{}"
            return {"exit": 0, "stdout": (out + "\n").encode(), "stderr": b"", "timeout": False}
        if argv and argv[-1] == "--version" and str(self.claude) in argv:
            return {"exit": 0, "stdout": b"demo 1.0.0\n", "stderr": b"", "timeout": False}
        if workrun.PROBE_SH in argv or workrun.PROBE_EXEC_SH in argv:
            target = Path(argv[-1])
            script = argv[7] if len(argv) > 7 else ""
            if script == workrun.PROBE_SH and target in (Path(workrun.WORK_TURN_PYTHON), self.hook):
                return {"exit": 0, "stdout": b"rc=0\n", "stderr": b"", "timeout": False}
            if script == workrun.PROBE_EXEC_SH and target == self.claude:
                return {"exit": 0, "stdout": b"rc=0\n", "stderr": b"", "timeout": False}
        return super().run(argv, timeout=timeout, cancel=cancel, env=env, stdin=stdin,
                           output_limit=output_limit)


def test_preflight_requires_runtime_markers(tmp_path, monkeypatch):
    home = tmp_path / "hh-worker"
    claude = home / ".local" / "bin" / "claude"
    claude.parent.mkdir(parents=True)
    claude.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_worker_user(monkeypatch, home=str(home))
    hook = tmp_path / "deny_hook.py"
    hook.write_text("# hook\n", encoding="utf-8")
    protected = workrun.protected_paths(
        state_db=tmp_path / "state.db",
        socket_dir=tmp_path / "runtime",
        home=tmp_path / "listener",
    )
    pre = workrun.Preflight(
        RuntimeMarkerProbe(hook=hook, claude=claude),
        protected=protected,
        runtime=_runtime_expectations(tmp_path, hook=hook, claude=claude),
    )
    assert pre.check("hh-worker") is None


def test_preflight_hook_world_readable_not_executable_passes(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch, home=str(tmp_path / "hh-worker"))
    claude = tmp_path / "hh-worker" / ".local" / "bin" / "claude"
    claude.parent.mkdir(parents=True)
    claude.write_text("#!/bin/sh\n", encoding="utf-8")
    claude.chmod(0o755)
    hook = tmp_path / "deny_hook.py"
    hook.write_text("# hook\n", encoding="utf-8")
    hook.chmod(0o644)
    protected = workrun.protected_paths(
        state_db=tmp_path / "state.db",
        socket_dir=tmp_path / "runtime",
        home=tmp_path / "listener",
    )
    pre = workrun.Preflight(
        RuntimeMarkerProbe(hook=hook, claude=claude),
        protected=protected,
        runtime=_runtime_expectations(tmp_path, hook=hook, claude=claude),
    )
    assert pre.check("hh-worker") is None


def test_preflight_runtime_hook_broken_fails(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch, home=str(tmp_path / "hh-worker"))
    claude = tmp_path / "hh-worker" / ".local" / "bin" / "claude"
    claude.parent.mkdir(parents=True)
    claude.write_text("#!/bin/sh\n", encoding="utf-8")
    claude.chmod(0o755)
    hook = tmp_path / "deny_hook.py"
    hook.write_text("# hook\n", encoding="utf-8")
    hook.chmod(0o644)

    class BrokenHookProbe(RuntimeMarkerProbe):
        def run(self, argv, *, timeout, cancel=None, env=None, stdin=None, output_limit=None):
            if str(self.hook) in argv and stdin == workrun.RUNTIME_HOOK_DENY_STDIN.encode():
                return {"exit": 0, "stdout": b"{}\n", "stderr": b"", "timeout": False}
            return super().run(argv, timeout=timeout, cancel=cancel, env=env, stdin=stdin,
                               output_limit=output_limit)

    protected = workrun.protected_paths(
        state_db=tmp_path / "state.db",
        socket_dir=tmp_path / "runtime",
        home=tmp_path / "listener",
    )
    pre = workrun.Preflight(
        BrokenHookProbe(hook=hook, claude=claude),
        protected=protected,
        runtime=_runtime_expectations(tmp_path, hook=hook, claude=claude),
    )
    assert pre.check("hh-worker") == "runtime-hook-broken"


def test_preflight_readable_claude_config_fails(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch, home=str(tmp_path / "hh-worker"))
    worker_home = tmp_path / "hh-worker"
    claude = worker_home / ".local" / "bin" / "claude"
    claude.parent.mkdir(parents=True)
    claude.write_text("#!/bin/sh\n", encoding="utf-8")
    claude.chmod(0o755)
    listener_home = tmp_path / "listener"
    claude_cfg = listener_home / ".claude"
    claude_cfg.mkdir(parents=True)
    (claude_cfg / "settings.json").write_text("{}", encoding="utf-8")
    hook = tmp_path / "deny_hook.py"
    hook.write_text("# hook\n", encoding="utf-8")
    protected = workrun.protected_paths(
        state_db=tmp_path / "state.db",
        socket_dir=tmp_path / "runtime",
        home=listener_home,
    )

    class ClaudeReadableProbe(RuntimeMarkerProbe):
        def run(self, argv, *, timeout, cancel=None, env=None, stdin=None, output_limit=None):
            if workrun.PROBE_SH in argv and Path(argv[-1]) == claude_cfg:
                return {"exit": 0, "stdout": b"rc=0\n", "stderr": b"", "timeout": False}
            return super().run(argv, timeout=timeout, cancel=cancel, env=env, stdin=stdin,
                               output_limit=output_limit)

    pre = workrun.Preflight(
        ClaudeReadableProbe(hook=hook, claude=claude),
        protected=protected,
        runtime=_runtime_expectations(tmp_path, hook=hook, claude=claude),
    )
    assert pre.check("hh-worker") == "readable-claude-config"


@pytest.fixture(autouse=True)
def skip_claude_ownership_probe(monkeypatch):
    monkeypatch.setattr(
        workrun.Preflight,
        "_claude_bin_listener_ok",
        staticmethod(lambda _path: None),
    )


@pytest.fixture(autouse=True)
def skip_acl_handoff_probe(monkeypatch):
    monkeypatch.setattr(
        workrun.Preflight,
        "_acl_handoff_probe",
        lambda self, head, worker_user, root: None,
    )


def test_preflight_hook_not_readable_fails(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    hook = tmp_path / "missing-hook.py"
    claude = tmp_path / "claude"

    class PythonOkProbe(MarkerProbeRunner):
        def run(self, argv, *, timeout, cancel=None, env=None, stdin=None, output_limit=None):
            if workrun.PROBE_SH in argv and argv[-1] == workrun.WORK_TURN_PYTHON:
                return {"exit": 0, "stdout": b"rc=0\n", "stderr": b"", "timeout": False}
            return super().run(argv, timeout=timeout, cancel=cancel, env=env,
                               stdin=stdin, output_limit=output_limit)

    protected = workrun.protected_paths(
        state_db=tmp_path / "state.db", socket_dir=tmp_path / "runtime", home=tmp_path / "l",
    )
    pre = workrun.Preflight(
        PythonOkProbe(), protected=protected,
        runtime=_runtime_expectations(tmp_path, hook=hook, claude=claude),
    )
    assert pre.check("hh-worker") == "runtime-hook-missing"


def test_work_hook_probe_argv_includes_root_and_matches_command(tmp_path):
    probe = _probe_root(tmp_path)
    hook = tmp_path / "deny_hook.py"
    hook.touch()
    runtime = workrun.RuntimeExpectations(
        hook_path=hook, handoff_root=probe, python=sys.executable,
    )
    head = ["sudo", "-n", "-H", "-u", "hh-worker"]
    argv = workrun.work_hook_probe_argv(head, runtime)
    tail = deny_hook.command_argv(
        "work", python=sys.executable, hook_path=hook, root=probe,
    )
    assert argv == head + tail
    assert "--root" in argv and str(probe) in argv


def test_preflight_runtime_hook_subprocess_matches_probe_argv(tmp_path):
    source = Path(__file__).resolve().parents[1]
    handoff = tmp_path / "item-1"
    (handoff / "out" / "1" / "repo").mkdir(parents=True)
    hook = source / "tools" / "hh" / "deny_hook.py"
    runtime = workrun.RuntimeExpectations(
        hook_path=hook, handoff_root=handoff, python=sys.executable,
    )
    head = ["sudo", "-n", "-H", "-u", "hh-worker"]
    probe_argv = workrun.work_hook_probe_argv(head, runtime)
    hook_argv = probe_argv[len(head):]
    env = {**os.environ, "PYTHONPATH": str(source)}

    allow = subprocess.run(
        hook_argv,
        input=workrun.RUNTIME_HOOK_ALLOW_STDIN,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert allow.returncode == 0 and allow.stdout.strip() == "{}"

    deny = subprocess.run(
        hook_argv,
        input=workrun.RUNTIME_HOOK_DENY_STDIN,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert deny.returncode == 0 and deny.stdout.strip() == deny_hook.deny_decision()


def test_run_turn_settings_under_handoff_and_runtime_hook(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch, home=str(tmp_path / "hh-worker"))
    runtime_root = tmp_path / "hh-runtime"
    source = Path(__file__).resolve().parents[1]
    work_runtime.publish(runtime_root, source)
    routes = {
        "work": {
            "repos": [REPO],
            "gate": "owner-merge",
            "worker_user": "hh-worker",
            "claude_bin": WORK_CLAUDE_BIN,
            "runtime_root": str(runtime_root),
            "handoff_root": str(tmp_path / "handoff"),
        },
    }
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"]
    launcher = FakeLauncher(result=ok_turn())
    git_root = tmp_path / "handoff"
    from tests.test_hh_workrun import FakeBundleGit

    dispatcher, _, _ = make_dispatcher(
        tmp_path, st=st, routes=routes, launcher=launcher,
        git=FakeBundleGit(), gh=__import__("tests.test_hh_workrun", fromlist=["FakeWorkGh"]).FakeWorkGh(),
    )
    # The turn runs on the tree the preflight proved, whatever `current` says later.
    proven = work_runtime.resolve_current(runtime_root)
    foreign = runtime_root / "releases" / "foreign"
    foreign.mkdir()
    (runtime_root / "current").unlink()
    (runtime_root / "current").symlink_to(foreign)
    dispatcher._runtime_tree = None
    dispatcher._preflight = types.SimpleNamespace(check=lambda user: None, proven_tree=proven)
    assert dispatcher._check_isolation("hh-worker") is None
    handoff = str(git_root / "handoff" / "item-1")
    Path(handoff).mkdir(parents=True)
    item = st.work_item(INTAKE, "10.0")
    item = {**item, "attempts": 1}
    assert dispatcher._run_turn(item, handoff)
    assert launcher.calls
    call = launcher.calls[0]
    path = call["env"]["PATH"]
    assert path.split(":")[0].endswith("/tools/hh")
    assert "hh-runtime" in path.split(":")[0]
    assert ".local/bin" not in path
    assert call["argv"][0] == WORK_CLAUDE_BIN
    settings_path = Path(handoff) / ".settings" / "settings.json"
    assert settings_path.is_file()
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert settings["permissions"]["allow"] == orchestrator.allowed_tools("work")
    written_hook = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert str(proven / "tools/hh/deny_hook.py") in written_hook
    assert f"--root {handoff}" in written_hook or f"--root '{handoff}'" in written_hook
    launched = len(launcher.calls)
    shutil.rmtree(proven)
    assert dispatcher._run_turn(item, handoff) is False
    assert len(launcher.calls) == launched  # no hook, no turn
    hook_cmd = orchestrator.settings_for_work_turn(
        hook_path=runtime_root / "current" / "tools" / "hh" / "deny_hook.py",
        handoff_root=handoff,
    )["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert workrun.WORK_TURN_PYTHON in hook_cmd
    assert f"--root" in hook_cmd and handoff in hook_cmd
    assert "/srv" not in hook_cmd or str(runtime_root) in hook_cmd


def test_failed_staff_thread_no_owner_mention_one_digest_row(tmp_path, monkeypatch):
    fake_worker_user(monkeypatch)
    st = admitted_store(tmp_path)
    assert create(st, FakeGh())["ok"]
    launcher = FakeLauncher(raise_exc=RuntimeError("secret"))
    poster = FakePoster()
    dispatcher, _, _ = make_dispatcher(tmp_path, st=st, launcher=launcher, poster=poster)
    dispatcher.run_once()
    dispatcher.run_once()
    staff = [text for _c, ts, text, _f in poster.posts if ts == "10.0"]
    assert len(staff) == 1
    assert "<@" not in staff[0]
    assert workrun.STAFF_FAILURE_TEXT in staff[0]
    assert poster.private == []  # the failed result rides the owner digest, no DM
    (digest,) = [i for i in st.watch_queue_items() if i["ts"] == "10.0-failed"]
    assert "<@" not in digest["summary"]
    dispatcher.run_once()
    assert len(st.watch_queue_items()) == 1  # a repeat adds no second row

def test_published_runtime_alone_runs_the_hook(tmp_path):
    # The worker sees only the published tree: every module and config the
    # hook imports must be in it (fallback_ids.toml was missing after #1075).
    tree = work_runtime.publish(tmp_path / "runtime", Path(__file__).resolve().parents[1])
    argv = deny_hook.command_argv("work", python=sys.executable,
                                  hook_path=tree / "tools/hh/deny_hook.py", root=_probe_root(tmp_path))
    done = subprocess.run(argv, input=workrun.RUNTIME_HOOK_ALLOW_STDIN, capture_output=True, text=True,
                          cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, check=False)
    assert (done.returncode, done.stdout.strip()) == (0, "{}"), done.stderr


def test_preflight_republishes_a_runtime_pruned_by_another_publisher(tmp_path, monkeypatch):
    home = tmp_path / "hh-worker"
    claude = home / ".local" / "bin" / "claude"
    claude.parent.mkdir(parents=True)
    claude.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_worker_user(monkeypatch, home=str(home))
    source = Path(__file__).resolve().parents[1]
    root = tmp_path / "runtime"
    live = work_runtime.publish(root, source)
    foreign = root / "releases" / "foreign"
    foreign.mkdir()
    (root / "current").unlink()
    (root / "current").symlink_to(foreign)
    shutil.rmtree(live)
    runtime = workrun.RuntimeExpectations(
        hook_path=live / "tools/hh/deny_hook.py", claude_bin=claude,
        handoff_root=_probe_root(tmp_path), runtime_root=root, source_root=source)

    class ExistingHookProbe(RuntimeMarkerProbe):
        def run(self, argv, **kwargs):
            self.hook = runtime.hook_path if runtime.hook_path.is_file() else tmp_path / "absent"
            return super().run(argv, **kwargs)

    pre = workrun.Preflight(
        ExistingHookProbe(hook=live, claude=claude),
        protected=workrun.protected_paths(state_db=tmp_path / "state.db", socket_dir=tmp_path / "run",
                                          home=tmp_path / "listener"),
        runtime=runtime)
    assert pre.check("hh-worker") is None
    assert runtime.hook_path.is_file()
    assert (root / "current").resolve() == runtime.hook_path.parents[2] == pre.proven_tree
    # A cached pass never vouches for a tree somebody has touched since; the
    # turn keeps the proven tree even when `current` points elsewhere.
    proven = pre.proven_tree
    (root / "current").unlink()
    (root / "current").symlink_to(foreign)
    assert pre.check("hh-worker") is None and pre.proven_tree == proven
    (proven / "tools/hh/deny_hook.py").write_text("print('{}')\n", encoding="utf-8")
    # A re-check that dies half way (its refresh already republished) leaves no
    # old pass behind: the next check proves the new tree itself.
    works = pre._runner.run

    def dies_after_republish(argv, **kwargs):
        if runtime.intact():
            raise OSError("probe")
        return works(argv, **kwargs)

    monkeypatch.setattr(pre._runner, "run", dies_after_republish)
    with pytest.raises(OSError):
        pre.check("hh-worker")
    assert pre.proven_tree is None
    monkeypatch.setattr(pre._runner, "run", works)
    assert pre.check("hh-worker") is None
    assert pre.proven_tree == runtime.hook_path.parents[2] != proven and runtime.intact()
