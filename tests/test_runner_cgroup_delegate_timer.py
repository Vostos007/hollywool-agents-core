"""Таймер догона cgroup-делегирования раннеров: без root, с подменой корня и фальшивыми systemctl/install."""

import hashlib
import os
import re
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RS = ROOT / "root-scripts"
TIMER = RS / "runner-cgroup-delegate-timer.sh"
ROLLBACK = RS / "runner-cgroup-delegate-timer-rollback.sh"
DELEGATE = RS / "runner-cgroup-delegate.sh"
FORBIDDEN = re.compile(
    r"sudoers|visudo|passwd|useradd|usermod|authorized_keys|/etc/hw-root-apply"
    r"|/usr/local/sbin/hw-root-apply|chmod[ \t][^;|&]*\+s"
)

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "systemctl $*" >> "$FAKE_LOG"
case "$1" in
  is-enabled) [ -f "$FAKE_STATE/enabled" ] && echo enabled || { echo disabled; exit 1; } ;;
  is-active) [ -f "$FAKE_STATE/enabled" ] && echo active || { echo inactive; exit 3; } ;;
  enable) touch "$FAKE_STATE/enabled" ;;
  disable) rm -f "$FAKE_STATE/enabled" ;;
esac
exit 0
"""

FAKE_INSTALL = """#!/usr/bin/env bash
echo "install $*" >> "$FAKE_LOG"
mode=""; args=()
while [ $# -gt 0 ]; do
  case "$1" in -m) mode=$2; shift 2 ;; -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac
done
cp "${args[0]}" "${args[1]}" && chmod "$mode" "${args[1]}"
"""


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def make_env(tmp_path: Path) -> dict:
    fb = tmp_path / "fakebin"
    fb.mkdir()
    for name, body in (("systemctl", FAKE_SYSTEMCTL), ("install", FAKE_INSTALL)):
        (fb / name).write_text(body)
        (fb / name).chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    (tmp_path / "log").write_text("")
    env = dict(os.environ)
    env.update(
        PATH=f"{fb}:{env['PATH']}",
        HW_TIMER_TEST_ROOT=str(tmp_path / "root"),
        FAKE_LOG=str(tmp_path / "log"),
        FAKE_STATE=str(state),
    )
    return env


def run(script: Path, env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(script), *args], env=env, capture_output=True, text=True, timeout=60)


def libexec(tmp_path: Path) -> Path:
    return tmp_path / "root/usr/local/libexec/hw-runner-cgroup-delegate"


def test_dry_run_writes_nothing(tmp_path):
    env = make_env(tmp_path)
    r = run(TIMER, env)
    assert r.returncode == 0, r.stderr
    assert sha(DELEGATE) in r.stdout
    assert not (tmp_path / "root").exists()
    assert "enable --now" not in (tmp_path / "log").read_text()


def test_bad_argument_rejected(tmp_path):
    env = make_env(tmp_path)
    assert run(TIMER, env, "--x").returncode == 2
    assert run(ROLLBACK, env, "--x").returncode == 2


def test_apply_installs_pinned_copy_units_and_enables(tmp_path):
    env = make_env(tmp_path)
    r = run(TIMER, env, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    copy = libexec(tmp_path) / "runner-cgroup-delegate.sh"
    assert sha(copy) == sha(DELEGATE)
    assert (libexec(tmp_path) / "run-and-disable.sh").is_file()
    unit_dir = tmp_path / "root/etc/systemd/system"
    svc = (unit_dir / "hw-runner-cgroup-delegate.service").read_text()
    tmr = (unit_dir / "hw-runner-cgroup-delegate.timer").read_text()
    assert "Type=oneshot" in svc and "run-and-disable.sh" in svc and "TimeoutStartSec=" in svc
    assert "OnBootSec=5min" in tmr and "OnUnitActiveSec=10min" in tmr and "RandomizedDelaySec=60" in tmr
    log = (tmp_path / "log").read_text()
    assert "install -m 0755 -o root -g root" in log
    assert "systemctl daemon-reload" in log
    assert "systemctl enable --now hw-runner-cgroup-delegate.timer" in log
    created = (tmp_path / "root/var/lib/hw-root-apply/runner-cgroup-delegate-timer.created").read_text().split()
    assert len(created) == 4 and str(copy) in created
    assert sha(DELEGATE) in r.stdout


def _wrapper_env(tmp_path: Path, summary: str):
    env = make_env(tmp_path)
    assert run(TIMER, env, "--apply").returncode == 0
    copy = libexec(tmp_path) / "runner-cgroup-delegate.sh"
    copy.write_text(f"#!/usr/bin/env bash\ncat <<'EOT'\n== итог:\n{summary}\nEOT\nexit 0\n")
    (tmp_path / "log").write_text("")
    r = subprocess.run(
        ["bash", str(libexec(tmp_path) / "run-and-disable.sh")], env=env, capture_output=True, text=True, timeout=60
    )
    return r, (tmp_path / "log").read_text()


OK_LINES = "   OK:       github-runner\n   уже OK:   -\n   занят (повтори --apply позже): -\n   unknown (повтори --apply позже): -\n   FAIL:     -"


def test_wrapper_busy_keeps_timer(tmp_path):
    summary = OK_LINES.replace("позже): -\n   unknown", "позже): github-runner\n   unknown", 1)
    r, log = _wrapper_env(tmp_path, summary)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "disable" not in log


def test_wrapper_unknown_keeps_timer(tmp_path):
    summary = OK_LINES.replace("unknown (повтори --apply позже): -", "unknown (повтори --apply позже): u(unknown:x)")
    r, log = _wrapper_env(tmp_path, summary)
    assert "disable" not in log, r.stdout


def test_wrapper_all_ok_disables_timer(tmp_path):
    r, log = _wrapper_env(tmp_path, OK_LINES)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "systemctl disable --now hw-runner-cgroup-delegate.timer" in log


def test_wrapper_fail_disables_timer(tmp_path):
    summary = OK_LINES.replace("FAIL:     -", "FAIL:     github-runner(restart)")
    r, log = _wrapper_env(tmp_path, summary)
    assert "systemctl disable --now hw-runner-cgroup-delegate.timer" in log


def _no_summary(tmp_path: Path, exit_code: int):
    env = make_env(tmp_path)
    run(TIMER, env, "--apply")
    (libexec(tmp_path) / "runner-cgroup-delegate.sh").write_text(f"#!/usr/bin/env bash\necho boom\nexit {exit_code}\n")
    (tmp_path / "log").write_text("")
    r = subprocess.run(["bash", str(libexec(tmp_path) / "run-and-disable.sh")], env=env, capture_output=True, text=True)
    return r, (tmp_path / "log").read_text()


def test_wrapper_without_summary_rc1_disables_timer(tmp_path):
    r, log = _no_summary(tmp_path, 1)
    assert r.returncode == 1
    assert "сбой без итога rc=1, таймер выключен, нужен ручной разбор" in r.stdout
    assert "systemctl disable --now hw-runner-cgroup-delegate.timer" in log


def test_wrapper_without_summary_rc0_disables_timer(tmp_path):
    r, log = _no_summary(tmp_path, 0)
    assert "сбой без итога rc=0, таймер выключен" in r.stdout
    assert "systemctl disable --now hw-runner-cgroup-delegate.timer" in log


def test_wrapper_skips_when_manual_lock_held(tmp_path):
    env = make_env(tmp_path)
    run(TIMER, env, "--apply")
    marker = tmp_path / "ran"
    (libexec(tmp_path) / "runner-cgroup-delegate.sh").write_text(f"#!/usr/bin/env bash\ntouch {marker}\nexit 1\n")
    (tmp_path / "log").write_text("")
    lock = tmp_path / "root/var/lib/hw-root-apply/lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    locked = tmp_path / "locked"
    holder = subprocess.Popen(["flock", "-n", "-F", str(lock), "bash", "-c", 'touch "$1"; exec sleep 30', "_", str(locked)])
    try:
        for _ in range(50):
            if locked.exists():
                break
            assert holder.poll() is None, "lock holder exited before acquiring the lock"
            time.sleep(0.1)
        assert locked.exists(), "lock holder did not acquire the lock"
        assert holder.poll() is None, "lock holder exited before wrapper launch"
        r = subprocess.run(["bash", str(libexec(tmp_path) / "run-and-disable.sh")], env=env, capture_output=True, text=True, timeout=30)
    finally:
        holder.kill()
        holder.wait()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ручной запуск идёт, пропуск" in r.stdout
    assert not marker.exists()
    assert "disable" not in (tmp_path / "log").read_text()


def test_no_forbidden_patterns():
    for p in (TIMER, ROLLBACK):
        assert not FORBIDDEN.search(p.read_text()), p.name


def test_test_root_ignored_inside_root_clone(tmp_path):
    text = TIMER.read_text()
    assert "/var/lib/hw-root-apply/*" in text and "HW_TIMER_TEST_ROOT" in text


def test_rollback_removes_only_listed_paths(tmp_path):
    env = make_env(tmp_path)
    assert run(TIMER, env, "--apply").returncode == 0
    foreign = libexec(tmp_path) / "foreign.txt"
    foreign.write_text("x")
    unit_dir = tmp_path / "root/etc/systemd/system"
    other_unit = unit_dir / "other.service"
    other_unit.write_text("x")
    dry = run(ROLLBACK, env)
    assert dry.returncode == 0 and (unit_dir / "hw-runner-cgroup-delegate.timer").exists()
    r = run(ROLLBACK, env, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (unit_dir / "hw-runner-cgroup-delegate.timer").exists()
    assert not (unit_dir / "hw-runner-cgroup-delegate.service").exists()
    assert not (libexec(tmp_path) / "runner-cgroup-delegate.sh").exists()
    assert foreign.exists() and other_unit.exists()
    assert "systemctl disable --now hw-runner-cgroup-delegate.timer" in (tmp_path / "log").read_text()


def test_rollback_failed_removal_keeps_path_in_created(tmp_path):
    env = make_env(tmp_path)
    assert run(TIMER, env, "--apply").returncode == 0
    created = tmp_path / "root/var/lib/hw-root-apply/runner-cgroup-delegate-timer.created"
    stuck = libexec(tmp_path) / "run-and-disable.sh"
    saved = stuck.read_text()
    stuck.unlink()
    stuck.symlink_to(tmp_path / "elsewhere")  # симлинк не удаляется откатом
    r = run(ROLLBACK, env, "--apply")
    assert r.returncode == 1, r.stdout
    assert created.read_text().split() == [str(stuck)]
    assert not (libexec(tmp_path) / "runner-cgroup-delegate.sh").exists()
    stuck.unlink()
    stuck.write_text(saved)  # повторный откат видит оставшийся путь
    r2 = run(ROLLBACK, env, "--apply")
    assert r2.returncode == 0, r2.stdout
    assert str(stuck) in r2.stdout and not stuck.exists() and not created.exists()
