"""POSIX ACL hand-off: setfacl argv, grant failures, preflight probe."""
import os
import pwd
import stat
import subprocess
from pathlib import Path

import pytest

from tests.test_hh_workrun import MarkerProbeRunner, fake_worker_user
from tests.test_hh_workrun_r3 import BASE, ScriptedRunner, git_script
from tools.hh import workrun


def _protected(tmp_path):
    return workrun.protected_paths(
        state_db=tmp_path / "state.db",
        socket_dir=tmp_path / "runtime",
        home=tmp_path / "listener",
    )


@pytest.mark.parametrize(
    "short,want",
    [("r", "r--"), ("rw", "rw-"), ("rwx", "rwx"), ("r-x", "r-x"), ("r--", "r--")],
)
def test_normalize_getfacl_perms(short, want):
    assert workrun._normalize_getfacl_perms(short) == want


@pytest.mark.parametrize("raw,user,perm,uid", [
    (b"user:1001:r--\ngroup::r--\n", "hh-support", "r", 1001),
    (b"user:hh-support:r--\ngroup::r--\n", "hh-support", "r", 1001),
    (b"user:1001:rw-\n", "worker", "rw", 1001),
])
def test_acl_entry_present_unit_captured_getfacl(raw, user, perm, uid):
    assert workrun.acl_entry_present(raw, user, perm, worker_uid=uid)


def test_acl_entry_present_rejects_noisy_subject():
    raw = b"user:other:r--\n"
    assert not workrun.acl_entry_present(raw, "hh-support", "r", worker_uid=1001)


def _acl_integration_root(tmp_path: Path) -> Path | None:
    for root in (tmp_path, Path("/tmp")):
        if workrun.tmp_path_supports_posix_acl(root):
            return root
    return None


@pytest.mark.skipif(not workrun.setfacl_available(), reason="/usr/bin/setfacl missing")
def test_grant_readback_real_getfacl(tmp_path):
    root = _acl_integration_root(tmp_path)
    if root is None:
        pytest.skip("no tmp_path or /tmp supports POSIX ACL user entries")
    probe = root / f".acl-readback-{os.getpid()}"
    uid = os.getuid()
    worker = pwd.getpwuid(uid).pw_name
    runner = workrun.CommandRunner()
    try:
        probe.write_bytes(b"x\n")
        probe.chmod(0o600)
        assert workrun.grant_worker_acl(runner, worker, "r", probe, worker_uid=uid)
        raw = workrun.read_acl(runner, probe)
        assert raw is not None
        assert workrun.acl_entry_present(raw, worker, "r", worker_uid=uid)
        assert b"getfacl:" not in raw
    finally:
        probe.unlink(missing_ok=True)


def test_setfacl_grant_argv_fixed_shape():
    worker = pwd.getpwuid(os.getuid()).pw_name
    argv = workrun.setfacl_grant_argv(worker, "r", "/srv/hh/a.md")
    assert argv == ["/usr/bin/setfacl", "-m", f"u:{worker}:r", "--", "/srv/hh/a.md"]


def test_setfacl_handoff_grant_argv_clears_base_group_other():
    uid = os.getuid()
    argv = workrun.setfacl_handoff_grant_argv("hh-support", "r", "/srv/hh/a.md", worker_uid=uid)
    assert argv == [
        "/usr/bin/setfacl", "-m", f"u:{uid}:r,g::---,o::---", "--", "/srv/hh/a.md",
    ]


@pytest.mark.parametrize("user,perm", [
    ("../bad", "r"),
    ("hh support", "r"),
    ("hh", "rxw;rm"),
])
def test_setfacl_grant_argv_rejects_bad_inputs(user, perm):
    with pytest.raises(ValueError):
        workrun.setfacl_grant_argv(user, perm, "x")


def test_grant_worker_acl_fails_closed_on_noisy_stderr(tmp_path):
    class NoisyRunner:
        def run(self, argv, *, timeout, cancel=None, env=None, output_limit=None, stdin=None):
            return {"exit": 0, "stdout": b"", "stderr": b"warn\n", "timeout": False}

    worker = pwd.getpwuid(os.getuid()).pw_name
    path = tmp_path / "f"
    path.write_bytes(b"x")
    assert not workrun.grant_worker_acl(NoisyRunner(), worker, "r", path)


def test_acl_handoff_probe_missing_setfacl(tmp_path, monkeypatch):
    monkeypatch.setattr(workrun, "setfacl_available", lambda: False)
    pre = workrun.Preflight(MarkerProbeRunner(), protected=_protected(tmp_path))
    assert pre._acl_handoff_probe([], "hh-worker", tmp_path / "probe") == "runtime-setfacl-missing"


@pytest.mark.skipif(not workrun.setfacl_available(), reason="/usr/bin/setfacl missing")
def test_prepare_grants_worker_read_via_acl(tmp_path):
    root = _acl_integration_root(tmp_path)
    if root is None:
        pytest.skip("no tmp_path or /tmp supports POSIX ACL user entries")
    worker = pwd.getpwuid(os.getuid()).pw_name
    uid = os.getuid()
    runner = workrun.CommandRunner()
    handoff_in = root / f"complaint-acl-{os.getpid()}"
    handoff_in.mkdir(parents=True, exist_ok=True)
    complaint = handoff_in / "complaint.md"
    try:
        fd = os.open(complaint, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(b"masked\n")
        assert complaint.stat().st_mode & 0o777 == 0o600
        assert workrun.grant_worker_acl(runner, worker, "r", complaint, worker_uid=uid)
        raw = workrun.read_acl(runner, complaint)
        assert raw is not None
        assert workrun.acl_entry_present(raw, worker, "r", worker_uid=uid)
    finally:
        complaint.unlink(missing_ok=True)
        handoff_in.rmdir()


class _AclHandoffProbeRunner:
    """Real setfacl/getfacl; scripted read probes for .acl-probe / .acl-control files."""

    def __init__(self, *, grant_ok: bool = True, real=None):
        self._real = real or workrun.CommandRunner()
        self._grant_ok = grant_ok

    def run(self, argv, *, timeout, cancel=None, env=None, stdin=None, output_limit=None):
        if argv and argv[0] == workrun.SETFACL_BIN and not self._grant_ok:
            return {"exit": 1, "stdout": b"", "stderr": b"", "timeout": False}
        if argv and argv[0] in (workrun.SETFACL_BIN, workrun.GETFACL_BIN):
            return self._real.run(
                argv, timeout=timeout, env=env, output_limit=output_limit, stdin=stdin,
            )
        target = Path(argv[-1]) if argv else None
        if workrun.PROBE_SH in argv and target is not None:
            if target.name == "probe" or target.name.startswith(".acl-probe-"):
                return {"exit": 0, "stdout": b"rc=0\n", "stderr": b"", "timeout": False}
            if target.name.startswith(".acl-control-"):
                return {"exit": 0, "stdout": b"rc=1\n", "stderr": b"", "timeout": False}
        return {"exit": 1, "stdout": b"", "stderr": b"unexpected\n", "timeout": False}


def _handoff_acl_root(tmp_path: Path) -> Path | None:
    root = _acl_integration_root(tmp_path)
    return root / "handoff-probe" if root is not None else None


@pytest.mark.skipif(not workrun.setfacl_available(), reason="/usr/bin/setfacl missing")
def test_acl_handoff_probe_success(tmp_path, monkeypatch):
    probe_root = _handoff_acl_root(tmp_path)
    if probe_root is None:
        pytest.skip("no tmp_path or /tmp supports POSIX ACL user entries")
    worker = "nobody"
    entry = pwd.getpwnam(worker)
    fake_worker_user(monkeypatch, uid=entry.pw_uid, name=worker)
    head = ["sudo", "-n", "-H", "-u", worker]
    pre = workrun.Preflight(_AclHandoffProbeRunner(), protected=_protected(tmp_path))
    assert pre._acl_handoff_probe(head, worker, probe_root) is None


@pytest.mark.skipif(not workrun.setfacl_available(), reason="/usr/bin/setfacl missing")
def test_acl_handoff_probe_grant_failure(tmp_path, monkeypatch):
    probe_root = _handoff_acl_root(tmp_path)
    if probe_root is None:
        pytest.skip("no tmp_path or /tmp supports POSIX ACL user entries")
    worker = "nobody"
    entry = pwd.getpwnam(worker)
    fake_worker_user(monkeypatch, uid=entry.pw_uid, name=worker)
    head = ["sudo", "-n", "-H", "-u", worker]
    pre = workrun.Preflight(
        _AclHandoffProbeRunner(grant_ok=False), protected=_protected(tmp_path))
    assert pre._acl_handoff_probe(head, worker, probe_root) == "runtime-acl-grant"


def _assert_handoff_path_acl(runner, path: Path, worker: str, uid: int, want_perm: str) -> None:
    """Base group/other ACL classes must be --- (mask may still affect st_mode)."""
    raw = workrun.read_acl(runner, path)
    assert raw is not None, path
    assert workrun.acl_base_group_other_clear(raw), (path, raw.decode())
    assert b"group::---" in raw.splitlines(), (path, raw)
    assert b"other::---" in raw.splitlines(), (path, raw)
    assert workrun.acl_entry_present(raw, worker, want_perm, worker_uid=uid), (path, raw)
    if path.is_file():
        # Named-user ``r`` entries use a mask that can OR group read into st_mode;
        # require that other is never open and the base group class stayed empty.
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode & 0o007 == 0, (path, oct(mode))
        assert not any(
            line.startswith(b"group::") and line != b"group::---"
            for line in raw.splitlines()
        ), (path, raw)


@pytest.mark.skipif(not workrun.setfacl_available(), reason="/usr/bin/setfacl missing")
def test_handoff_acl_under_default_acl_clears_group_other(tmp_path):
    """Inherited default ACL must not leave group::r-x on listener hand-off paths."""
    base = _acl_integration_root(tmp_path)
    if base is None:
        pytest.skip("no tmp_path or /tmp supports POSIX ACL user entries")
    uid = os.getuid()
    worker = pwd.getpwuid(uid).pw_name
    workruns = base / f"handoff-default-acl-{os.getpid()}"
    workruns.mkdir()
    proc = subprocess.run(
        [workrun.SETFACL_BIN, "-m", f"d:u:{uid}:rwx", "--", str(workruns)],
        capture_output=True, env=workrun.hardened_env(), check=False,
    )
    if proc.returncode != 0:
        pytest.skip("filesystem lacks default ACL support")
    runner = ScriptedRunner(git_script())
    git = workrun.BundleGitSide(runner=runner, root=workruns)
    try:
        attempt = 3
        git.reset_handoff(42, attempt, worker_user=worker)
        handoff = Path(git.handoff_path("", 42))
        assert git.prepare("example/demo", 42, complaint_text=b"probe\n",
                           worker_user=worker) == str(handoff)
        checks = (
            (workruns, "--x"),
            (handoff.parent, "--x"),
            (handoff, "r-x"),
            (handoff / "in", "r-x"),
            (handoff / "out", "r-x"),
            (handoff / "out" / str(attempt), "rwx"),
            (handoff / "in" / "base.bundle", "r"),
            (handoff / "in" / "base.sha", "r"),
            (handoff / "in" / "complaint.md", "r"),
        )
        real_runner = workrun.CommandRunner()
        for path, want in checks:
            assert path.exists(), path
            _assert_handoff_path_acl(real_runner, path, worker, uid, want)
    finally:
        import shutil
        shutil.rmtree(workruns, ignore_errors=True)


@pytest.mark.skipif(not workrun.setfacl_available(), reason="/usr/bin/setfacl missing")
def test_reset_handoff_private_modes_and_worker_acl(tmp_path):
    root = _acl_integration_root(tmp_path)
    if root is None:
        pytest.skip("no tmp_path or /tmp supports POSIX ACL user entries")
    worker = pwd.getpwuid(os.getuid()).pw_name
    uid = os.getuid()
    runner = workrun.CommandRunner()
    git = workrun.BundleGitSide(runner=runner, root=root / "workruns")
    git.reset_handoff(42, 3, worker_user=worker)
    handoff = Path(git.handoff_path("", 42))
    checks = (
        (root / "workruns", "--x"),
        (handoff.parent, "--x"),
        (handoff, "r-x"),
        (handoff / "in", "r-x"),
        (handoff / "out", "r-x"),
        (handoff / "out" / "3", "rwx"),
    )
    for path, want in checks:
        assert path.exists()
        raw = workrun.read_acl(runner, path)
        assert raw is not None
        assert workrun.acl_base_group_other_clear(raw), (path, raw)
        assert workrun.acl_entry_present(raw, worker, want, worker_uid=uid), (path, raw)


@pytest.mark.skipif(not workrun.setfacl_available(), reason="/usr/bin/setfacl missing")
def test_prepare_root_matches_listener_startup_layout(tmp_path, monkeypatch):
    """Closed root + default ACL + .probe child: prepare_root then ACL preflight must pass."""
    base = _acl_integration_root(tmp_path)
    if base is None:
        pytest.skip("no tmp_path or /tmp supports POSIX ACL user entries")
    worker = "nobody"
    entry = pwd.getpwnam(worker)
    uid = entry.pw_uid
    fake_worker_user(monkeypatch, uid=uid, name=worker)
    workruns = base / f"listener-handoff-{os.getpid()}"
    workruns.mkdir(mode=0o700)
    proc = subprocess.run(
        [workrun.SETFACL_BIN, "-m", f"d:u:{os.getuid()}:rwx", "--", str(workruns)],
        capture_output=True, env=workrun.hardened_env(), check=False,
    )
    if proc.returncode != 0:
        pytest.skip("filesystem lacks default ACL support")
    probe_dir = workruns / ".probe"
    # Pre-prepare listener: .probe exists; root is 0700 but lacks worker --x.
    probe_dir.mkdir()
    runner = workrun.CommandRunner()
    git = workrun.BundleGitSide(runner=runner, root=workruns)
    git.prepare_root(worker, probe=probe_dir)
    head = ["sudo", "-n", "-H", "-u", worker]
    pre = workrun.Preflight(_AclHandoffProbeRunner(), protected=_protected(tmp_path))
    assert pre._acl_handoff_probe(head, worker, workruns) is None
    for path in (workruns, probe_dir):
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode & 0o007 == 0, (path, oct(mode))
    _assert_handoff_path_acl(runner, workruns, worker, uid, "--x")
    _assert_handoff_path_acl(runner, probe_dir, worker, uid, "r-x")
    import shutil
    shutil.rmtree(workruns, ignore_errors=True)


@pytest.mark.skipif(not workrun.setfacl_available(), reason="/usr/bin/setfacl missing")
def test_preflight_prepare_root_grant_failure_returns_reason(tmp_path, monkeypatch):
    base = _acl_integration_root(tmp_path)
    if base is None:
        pytest.skip("no tmp_path or /tmp supports POSIX ACL user entries")
    workruns = base / f"prepare-grant-fail-{os.getpid()}"
    workruns.mkdir(mode=0o700)
    probe_dir = workruns / ".probe"
    runner = _AclHandoffProbeRunner(grant_ok=False)
    git = workrun.BundleGitSide(runner=runner, root=workruns)
    fake_worker_user(monkeypatch)
    pre = workrun.Preflight(
        MarkerProbeRunner(), protected=_protected(tmp_path), git=git, handoff_probe=probe_dir,
    )
    assert pre.check("hh-worker") == "runtime-root-acl"
    pre_acl = workrun.Preflight(_AclHandoffProbeRunner(grant_ok=False), protected=_protected(tmp_path))
    worker = pwd.getpwuid(os.getuid()).pw_name
    assert pre_acl._acl_handoff_probe([], worker, workruns) == "runtime-acl-grant"
    import shutil
    shutil.rmtree(workruns, ignore_errors=True)


@pytest.mark.skipif(not workrun.setfacl_available(), reason="/usr/bin/setfacl missing")
def test_acl_handoff_probe_readback_failure(tmp_path, monkeypatch):
    probe_root = _handoff_acl_root(tmp_path)
    if probe_root is None:
        pytest.skip("no tmp_path or /tmp supports POSIX ACL user entries")
    worker = "nobody"
    entry = pwd.getpwnam(worker)
    fake_worker_user(monkeypatch, uid=entry.pw_uid, name=worker)
    head = ["sudo", "-n", "-H", "-u", worker]
    monkeypatch.setattr(workrun, "read_acl", lambda _runner, _path: None)
    pre = workrun.Preflight(_AclHandoffProbeRunner(), protected=_protected(tmp_path))
    # grant_handoff_acl readbacks every path; a broken read_acl fails closed at grant.
    assert pre._acl_handoff_probe(head, worker, probe_root) == "runtime-acl-grant"