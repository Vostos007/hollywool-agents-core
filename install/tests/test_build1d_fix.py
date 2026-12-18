import json
import inspect
import shlex
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

import periodic_check as PC


def _tree_snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _live_systemd(repo: Path, agents_home: Path, home: Path, user_dir: Path,
                  initial_linger: str, real_check: bool = False, check_env: Path | None = None,
                  fail_start: bool = False):
    state = {"linger": initial_linger}
    commands: list[list[str]] = []

    def run(cmd, capture_output=True, text=True):
        commands.append(cmd)
        joined = " ".join(cmd)
        if "show-user" in joined:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"Linger={state['linger']}\n", stderr="")
        if "enable-linger" in joined:
            state["linger"] = "yes"
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "disable-linger" in joined:
            state["linger"] = "no"
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "is-active" in joined:
            return subprocess.CompletedProcess(cmd, 0, stdout="active\n", stderr="")
        if "start" in joined:
            if fail_start:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="forced start failure")
            line = next(line for line in (user_dir / PC.SERVICE_NAME).read_text().splitlines()
                         if line.startswith("ExecStart="))
            command = shlex.split(line.split("=", 1)[1])
            if real_check:
                result = subprocess.run(command, capture_output=True, text=True,
                                        env={"AGENTS_HOME": str(check_env or agents_home), "HOME": str(home)})
                output = result.stdout
            else:
                output = json.dumps({"ok": True})
            with (agents_home / ".periodic-check.log").open("a", encoding="utf-8") as log:
                log.write(output + "\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "show" in joined:
            return subprocess.CompletedProcess(cmd, 0,
                                               stdout="Result=success\nExecMainStatus=0\n", stderr="")
        if "list-timers" in joined:
            return subprocess.CompletedProcess(cmd, 0, stdout="existing.timer\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return state, commands, run


def test_build1d_fix_live_check_writes_state_to_b_and_preserves_a(tmp_path: Path, monkeypatch):
    repo = Path(__file__).resolve().parents[2]
    live, target, home, user_dir = (tmp_path / name for name in ("live", "target", "home", "user"))
    for root in (live, target, home, user_dir):
        root.mkdir()
    shutil.copy2(repo / "CANON.md", target / "CANON.md")
    shutil.copy2(repo / "CANON.md", live / "CANON.md")
    live_state = live / ".contour-state.json"
    live_state.write_bytes(b"before\n")
    before_live = _tree_snapshot(live)
    monkeypatch.setenv("AGENTS_HOME", str(live))
    _, commands, fake = _live_systemd(repo, target, home, user_dir, "yes", real_check=True, check_env=live)

    with patch("periodic_check._run_cmd", side_effect=fake):
        result = PC.install_systemd(repo, target, user_dir=user_dir)

    assert result["ok"] is True
    assert (target / ".contour-state.json").exists()
    assert _tree_snapshot(live) == before_live
    assert "--root" in (user_dir / PC.SERVICE_NAME).read_text()
    assert any("start" in " ".join(cmd) for cmd in commands)


@pytest.mark.parametrize("initial,expected_disable", [("no", True), ("yes", False)])
def test_build1d_fix_live_install_uninstall_restores_linger(tmp_path: Path, initial: str, expected_disable: bool):
    repo = Path(__file__).resolve().parents[2]
    agents_home, home, user_dir = (tmp_path / name for name in ("agents", "home", "user"))
    for root in (agents_home, home, user_dir):
        root.mkdir()
    state, commands, fake = _live_systemd(repo, agents_home, home, user_dir, initial)
    with patch("periodic_check._run_cmd", side_effect=fake):
        result = PC.install_systemd(repo, agents_home, user_dir=user_dir)
        removed = PC.uninstall_systemd(user_dir=user_dir)
    assert result["ok"] is True
    assert removed["linger_restored"] is True
    assert state["linger"] == ("no" if initial == "no" else "yes")
    assert any("disable-linger" in " ".join(cmd) for cmd in commands) is expected_disable


def test_build1d_fix_rehearsal_preserves_four_isolation_axes_and_backup_linger(tmp_path: Path, monkeypatch):
    if "rehearsal" not in inspect.signature(PC.install_systemd).parameters:
        pytest.skip("baseline has no rehearsal mode")
    repo = Path(__file__).resolve().parents[2]
    agents_home, live, home, user_dir = (tmp_path / name for name in ("agents", "live", "home", "user"))
    live_user_dir = home / ".config" / "systemd" / "user"
    for root in (agents_home, live, home, user_dir, live_user_dir):
        root.mkdir(parents=True)
    (live_user_dir / "sentinel").write_bytes(b"outside")
    (live / ".contour-state.json").write_bytes(b"live")
    shutil.copy2(repo / "CANON.md", agents_home / "CANON.md")
    monkeypatch.setenv("AGENTS_HOME", str(live))
    monkeypatch.setenv("HOME", str(home))
    state, commands, fake = _live_systemd(repo, agents_home, home, user_dir, "yes")

    def axes():
        timers = PC._run_cmd(["systemctl", "--user", "list-timers", "--all"]).stdout.splitlines()
        linger = PC._run_cmd(["loginctl", "show-user", "tester", "--property=Linger"]).stdout.strip()
        return (_tree_snapshot(live_user_dir), timers, linger, _tree_snapshot(live))

    with patch("periodic_check._run_cmd", side_effect=fake):
        before = axes()
        result = PC.install_systemd(repo, agents_home, user_dir=user_dir, rehearsal=True, home=home)
        assert (user_dir / PC.LINGER_BACKUP_NAME).read_text() == "yes\n"
        removed = PC.uninstall_systemd(user_dir=user_dir, rehearsal=True)
        after = axes()

    assert result["rehearsal"] is True
    assert result["linger"] is True
    assert removed["linger_restored"] is False
    assert before == after
    assert (user_dir / PC.LINGER_BACKUP_NAME).exists() is False
    assert not any(cmd[0] == "systemctl" and "--user" in cmd and "list-timers" not in cmd
                   for cmd in commands)
    assert not any("enable-linger" in " ".join(cmd) or "disable-linger" in " ".join(cmd)
                   for cmd in commands)


@pytest.mark.parametrize("axis", range(4))
def test_build1d_fix_four_axis_negative_mutation_is_detected(tmp_path: Path, axis, monkeypatch):
    repo = Path(__file__).resolve().parents[2]
    agents_home, live, home, user_dir = (tmp_path / name for name in ("agents", "live", "home", "user"))
    live_user_dir = home / ".config" / "systemd" / "user"
    for root in (agents_home, live, home, user_dir, live_user_dir):
        root.mkdir(parents=True)
    shutil.copy2(repo / "CANON.md", agents_home / "CANON.md")
    (live / ".contour-state.json").write_bytes(b"same")
    timer_state = ["existing.timer"]
    monkeypatch.setenv("AGENTS_HOME", str(live))
    monkeypatch.setenv("HOME", str(home))
    linger_state, _, fake = _live_systemd(repo, agents_home, home, user_dir, "yes")

    def fake_with_timer(cmd, **kwargs):
        if "list-timers" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, "\n".join(timer_state) + "\n", "")
        return fake(cmd, **kwargs)

    def axes():
        timers = PC._run_cmd(["systemctl", "--user", "list-timers", "--all"]).stdout.splitlines()
        linger = PC._run_cmd(["loginctl", "show-user", "tester", "--property=Linger"]).stdout.strip()
        return (_tree_snapshot(live_user_dir), timers, linger, _tree_snapshot(live))

    original_probe = PC.probe_rehearsal_check

    def mutated_probe(*args, **kwargs):
        result = original_probe(*args, **kwargs)
        if axis == 0:
            (live_user_dir / "foreign.service").write_bytes(b"mutated")
        elif axis == 1:
            timer_state.append("mutated.timer")
        elif axis == 2:
            linger_state["linger"] = "no"
        else:
            (live / ".contour-state.json").write_bytes(b"mutated")
        return result

    with patch("periodic_check._run_cmd", side_effect=fake_with_timer), \
            patch("periodic_check.probe_rehearsal_check", side_effect=mutated_probe):
        before = axes()
        with pytest.raises(AssertionError):
            result = PC.install_systemd(repo, agents_home, user_dir=user_dir, rehearsal=True, home=home)
            PC.uninstall_systemd(user_dir=user_dir, rehearsal=True)
            assert before == axes()


def test_build1d_fix_rehearsal_uninstall_reports_no_linger_restore(tmp_path: Path):
    with patch("periodic_check._run_cmd"):
        result = PC.uninstall_systemd(user_dir=tmp_path / "user", rehearsal=True, linger_before=True)
    assert result["linger_restored"] is False


def test_build1d_fix_install_passes_explicit_home(tmp_path: Path):
    if "home" not in inspect.signature(PC.install).parameters:
        pytest.skip("baseline has no explicit home parameter")
    agents_home, home = tmp_path / "agents", tmp_path / "home"
    with patch("periodic_check.sys.platform", "linux"), patch("periodic_check.install_systemd") as install:
        install.return_value = {"ok": True}
        PC.install(agents_home=agents_home, home=home, systemd_dir=tmp_path / "user", rehearsal=True)
    assert install.call_args.args[1] == agents_home
    assert install.call_args.kwargs["home"] == home
    assert install.call_args.kwargs["rehearsal"] is True


@pytest.mark.parametrize("initial,fail_start", [("no", True), ("yes", True), ("no", False), ("yes", False)])
def test_build1d_fix_rollback_and_uninstall_restore_linger(tmp_path: Path, initial: str, fail_start: bool):
    repo = Path(__file__).resolve().parents[2]
    agents_home, home, user_dir = (tmp_path / name for name in ("agents", "home", "user"))
    for root in (agents_home, home, user_dir):
        root.mkdir()
    state, commands, fake = _live_systemd(repo, agents_home, home, user_dir, initial, fail_start=fail_start)
    with patch("periodic_check._run_cmd", side_effect=fake):
        result = PC.install_systemd(repo, agents_home, user_dir=user_dir)
        if fail_start:
            assert result["ok"] is False
            assert result["rolled_back"] is True
            assert list(user_dir.iterdir()) == []
        else:
            PC.uninstall_systemd(user_dir=user_dir)
    assert state["linger"] == ("no" if initial == "no" else "yes")
    assert any("disable-linger" in " ".join(cmd) for cmd in commands) is (initial == "no")


def test_build1d_fix_rollback_removes_existing_backups(tmp_path: Path):
    repo = Path(__file__).resolve().parents[2]
    agents_home, home, user_dir = (tmp_path / name for name in ("agents", "home", "user"))
    for root in (agents_home, home, user_dir):
        root.mkdir()
    (user_dir / PC.SERVICE_NAME).write_text("original service")
    (user_dir / PC.TIMER_NAME).write_text("original timer")
    _, _, fake = _live_systemd(repo, agents_home, home, user_dir, "yes", fail_start=True)
    with patch("periodic_check._run_cmd", side_effect=fake):
        result = PC.install_systemd(repo, agents_home, user_dir=user_dir)
    assert result["ok"] is False
    assert sorted(p.name for p in user_dir.iterdir()) == [PC.SERVICE_NAME, PC.TIMER_NAME]


def test_build1d_fix_rehearsal_requires_explicit_user_dir(tmp_path: Path):
    with patch("periodic_check._run_cmd") as run:
        with pytest.raises(RuntimeError, match="требует явного user_dir"):
            PC.install_systemd(tmp_path / "repo", tmp_path / "agents", rehearsal=True)
    assert run.call_count == 0


def test_build1d_fix_empty_rehearsal_probe_is_error(tmp_path: Path):
    with patch("periodic_check.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")):
        probe = PC.probe_rehearsal_check(tmp_path, tmp_path / "agents", tmp_path / "home")
    assert probe["error"] == "install/check не вернул JSON"


def test_build1d_fix_missing_loginctl_is_structured_failure(tmp_path: Path):
    with patch("periodic_check._run_cmd", side_effect=FileNotFoundError("loginctl")):
        result = PC.install_systemd(tmp_path / "repo", tmp_path / "agents", user_dir=tmp_path / "user")
    assert result["ok"] is False
    assert result["rolled_back"] is True
    assert "loginctl" in result["error"]


@pytest.mark.parametrize("action,kwargs", [
    (PC.install, {"apply_launchctl": True, "rehearsal": True}),
    (PC.install, {"apply_launchctl": True, "home": Path("tmp-home")}),
    (PC.status, {"apply_launchctl": True, "agents_home": Path("tmp-agents")}),
    (PC.uninstall, {"apply_launchctl": True, "rehearsal": True}),
])
def test_build1d_fix_darwin_rejects_isolated_flags(action, kwargs):
    with patch("periodic_check.sys.platform", "darwin"):
        with pytest.raises(NotImplementedError, match="launchd"):
            action(**kwargs)


def test_build1d_fix_rehearsal_probe_drops_codex_home(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", "/live/codex")
    with patch("periodic_check.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps({"ok": True}), "")
        PC.probe_rehearsal_check(tmp_path, tmp_path / "agents", tmp_path / "home")
    assert "CODEX_HOME" not in run.call_args.kwargs["env"]
