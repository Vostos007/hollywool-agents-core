import json
import subprocess
from pathlib import Path
from unittest.mock import patch
import pytest

import periodic_check as PC


def _fake_systemd(log_file: Path, check_line: str | None, linger: str = "Linger=yes",
                  fail_sub: str | None = None):
    def fake_run(cmd, capture_output=True, text=True):
        joined = " ".join(cmd)
        if fail_sub and fail_sub in joined:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="forced failure")
        if "is-active" in joined:
            return subprocess.CompletedProcess(cmd, 0, stdout="active\n", stderr="")
        if "show-user" in joined:
            return subprocess.CompletedProcess(cmd, 0, stdout=linger + "\n", stderr="")
        if "start" in joined and check_line is not None:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(check_line + "\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "show" in joined:
            return subprocess.CompletedProcess(cmd, 0, stdout="Result=success\nExecMainStatus=0\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    return fake_run


def test_periodic_check_unit_generation_includes_agents_home(tmp_path: Path):
    repo = tmp_path / "repo"
    agents_home = tmp_path / "custom_agents"
    svc = PC.service_content(repo, agents_home, python="/usr/bin/python3")
    assert f'Environment="AGENTS_HOME={agents_home.resolve()}"' in svc
    assert f"WorkingDirectory={repo.resolve()}" in svc
    assert f"ExecStart=/usr/bin/python3 {(repo / 'install' / 'check').resolve()}" in svc


def test_periodic_check_systemd_install_live_and_backup(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / ".agents"
    user_dir = tmp_path / "systemd" / "user"
    log = home / ".periodic-check.log"

    fake = _fake_systemd(log, '{"ok": true, "targets_ok": true, "coverage_complete": true}')
    with patch("periodic_check._run_cmd", side_effect=fake):
        res = PC.install_systemd(repo, home, user_dir=user_dir, python="/usr/bin/python3")
    assert res["ok"] is True
    assert res["tick_status"] == "live"
    assert res["linger"] is True
    assert (user_dir / PC.SERVICE_NAME).exists()
    assert (user_dir / PC.TIMER_NAME).exists()


def test_periodic_check_systemd_rollback_on_failure(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / ".agents"
    user_dir = tmp_path / "systemd" / "user"
    user_dir.mkdir(parents=True, exist_ok=True)
    svc = user_dir / PC.SERVICE_NAME
    svc.write_text("OLD_SVC")

    fake = _fake_systemd(tmp_path / "log", None, fail_sub="enable")
    with patch("periodic_check._run_cmd", side_effect=fake):
        res = PC.install_systemd(repo, home, user_dir=user_dir)
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert svc.read_text() == "OLD_SVC"


def test_periodic_check_systemd_rollback_disables_timer(tmp_path: Path):
    calls = []

    def fake(cmd, capture_output=True, text=True):
        calls.append(cmd)
        if "enable" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="forced failure")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("periodic_check._run_cmd", side_effect=fake):
        res = PC.install_systemd(tmp_path / "repo", tmp_path / ".agents", user_dir=tmp_path / "systemd" / "user")
    assert res["ok"] is False
    assert ["systemctl", "--user", "disable", "--now", PC.TIMER_NAME] in calls


def test_periodic_check_systemd_rollback_without_systemctl_is_contract_failure(tmp_path: Path):
    def fake(cmd, capture_output=True, text=True):
        if cmd[-1] == "daemon-reload":
            raise FileNotFoundError("systemctl")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("periodic_check._run_cmd", side_effect=fake):
        res = PC.install_systemd(tmp_path / "repo", tmp_path / ".agents", user_dir=tmp_path / "systemd" / "user")
    assert res["ok"] is False
    assert res["rolled_back"] is True


def test_periodic_check_install_rollback_when_check_not_ok(tmp_path: Path):
    """ok != true в JSON прогона при rc=0 - откат: is-active таймера недостаточно."""
    repo = tmp_path / "repo"
    home = tmp_path / ".agents"
    user_dir = tmp_path / "systemd" / "user"
    log = home / ".periodic-check.log"

    fake = _fake_systemd(log, '{"ok": false, "targets_ok": false}')
    with patch("periodic_check._run_cmd", side_effect=fake):
        res = PC.install_systemd(repo, home, user_dir=user_dir)
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert "ok != true" in res["error"]
    assert not (user_dir / PC.SERVICE_NAME).exists()


def test_periodic_check_install_rollback_when_linger_refused(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / ".agents"
    user_dir = tmp_path / "systemd" / "user"
    log = home / ".periodic-check.log"

    fake = _fake_systemd(log, '{"ok": true}', linger="Linger=no")
    with patch("periodic_check._run_cmd", side_effect=fake):
        res = PC.install_systemd(repo, home, user_dir=user_dir)
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert "enable-linger" in res["error"]


def test_periodic_check_probe_broken_when_no_json(tmp_path: Path):
    home = tmp_path / ".agents"
    log = home / ".periodic-check.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("")

    fake = _fake_systemd(log, None)
    with patch("periodic_check._run_cmd", side_effect=fake):
        probe = PC.probe_live_check(home)
    assert probe["live"] is False
    assert probe["stage"] == "check-json"
    assert "не записал" in probe["error"]


def test_periodic_check_parses_pretty_printed_check_json(tmp_path: Path):
    """install/check печатает json.dumps(..., indent=2) - многострочный JSON.
    Построчный разбор его не берёт: хвост лога разбирается целиком (raw_decode)."""
    home = tmp_path / ".agents"
    log = home / ".periodic-check.log"
    pretty = json.dumps({"ok": True, "targets_ok": True, "coverage_complete": True},
                        ensure_ascii=False, indent=2)

    fake = _fake_systemd(log, pretty)
    with patch("periodic_check._run_cmd", side_effect=fake):
        probe = PC.probe_live_check(home)
    assert probe["live"] is True
    assert probe["check"]["targets_ok"] is True
    assert probe["check"]["coverage_complete"] is True


def test_periodic_check_uninstall_removes_units(tmp_path: Path):
    user_dir = tmp_path / "systemd" / "user"
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / PC.SERVICE_NAME).write_text("svc")
    (user_dir / PC.TIMER_NAME).write_text("tmr")

    with patch("periodic_check._run_cmd", return_value=subprocess.CompletedProcess([], 0)):
        res = PC.uninstall_systemd(user_dir=user_dir)
    assert res["ok"] is True
    assert res["timer_removed"] is True and res["service_removed"] is True
    assert not (user_dir / PC.SERVICE_NAME).exists()
    assert not (user_dir / PC.TIMER_NAME).exists()


def test_periodic_check_status_reports_last_check(tmp_path: Path):
    home = tmp_path / ".agents"
    log = home / ".periodic-check.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text('{"ok": true, "targets_ok": true}\n')

    def fake_run(cmd, capture_output=True, text=True):
        joined = " ".join(cmd)
        if "is-active" in joined:
            return subprocess.CompletedProcess(cmd, 0, stdout="active\n", stderr="")
        if "show-user" in joined:
            return subprocess.CompletedProcess(cmd, 0, stdout="Linger=yes\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("periodic_check._run_cmd", side_effect=fake_run):
        st = PC.status_systemd(home, user_dir=tmp_path / "user")
    assert st["is_active"] is True
    assert st["linger"] is True
    assert st["last_check_ok"] is True
    assert st["last_check"]["targets_ok"] is True


def test_periodic_check_darwin_guard_without_apply_launchctl():
    with patch("sys.platform", "darwin"):
        with pytest.raises(RuntimeError, match="запрещён владельцем"):
            PC.install(apply_launchctl=False)
