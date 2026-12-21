"""Finding B7 + stable install (20.11.2026): units run the committed release.

Given/When/Then: `install.sh --print-units` prints the units; each service
runs `python -m tools.hh.…` with WorkingDirectory and PYTHONPATH pointing at
the stable `~/.local/share/hh/current` symlink, never at a checkout. The
full script is exercised against a temp HOME and a temp git repo: it exports
the committed HEAD into releases/<sha>, repoints `current`, refuses a dirty
tree and prunes old releases.
"""
import configparser
import os
import pathlib
import shutil
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
INSTALL = REPO_ROOT / "tools" / "hh" / "install.sh"
CURRENT = "~/.local/share/hh/current"


def print_units() -> dict[str, str]:
    proc = subprocess.run(
        ["bash", str(INSTALL), "--print-units"],
        capture_output=True, text=True, check=True,
    )
    units: dict[str, str] = {}
    current = None
    for line in proc.stdout.splitlines():
        if line.startswith("hh-") and line.endswith((".service", ".timer")):
            current = line.strip()
            units[current] = ""
        elif current is not None:
            units[current] += line + "\n"
    return units


def parse(name: str, body: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.read_string(body)
    assert parser.has_section("Unit"), f"{name}: no [Unit] section"
    assert parser.has_section("Service") or name.endswith(".timer"), f"{name}: no [Service] section"
    return parser


def test_units_use_the_stable_current_path_and_always_restart():
    units = print_units()
    assert set(units) == {
        "hh-listener.service", "hh-wrapup.service", "hh-wrapup.timer",
        "hh-watchdog.service", "hh-watchdog.timer", "hh-notify@.service",
    }
    expected = os.path.expanduser(CURRENT)
    for name in ("hh-listener.service", "hh-wrapup.service"):
        unit = parse(name, units[name])
        exec_start = unit["Service"]["ExecStart"]
        # Finding B7: run the module (-m tools.hh.…), not the file path —
        # a file path put tools/hh on sys.path and broke `import tools.hh`.
        module = "tools.hh.listener" if "listener" in name else "tools.hh.wrapup"
        assert f"-m {module}" in exec_start, exec_start
        # The stable install path (20.11.2026): the units never point at a
        # checkout that can be deleted out from under the running bot.
        assert unit["Service"]["WorkingDirectory"] == expected
        assert f"Environment=PYTHONPATH={expected}" in units[name]
        assert "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin" in units[name]
    # The listener restarts even after a clean exit: never stay down.
    listener = parse("hh-listener.service", units["hh-listener.service"])
    assert listener["Service"]["Restart"] == "always"
    timer = parse("hh-wrapup.timer", units["hh-wrapup.timer"])
    assert "21:00" in timer["Timer"]["OnCalendar"] and "Europe/Moscow" in timer["Timer"]["OnCalendar"]


def assert_watchdog_units(units):
    listener = parse("hh-listener.service", units["hh-listener.service"])
    assert listener["Unit"]["OnFailure"] == "hh-notify@%n.service"
    assert listener["Service"]["RestartMode"] == "direct"
    assert listener["Service"].getint("LimitNOFILE") == 8192
    # The limit must be reachable at the configured restart cadence.
    burst = listener["Unit"].getint("StartLimitBurst")
    assert burst > 0
    assert listener["Unit"].getint("StartLimitIntervalSec") > burst * listener["Service"].getint("RestartSec")
    for name, cmd in (
        ("hh-watchdog.service", "tools.hh.watchdog"),
        ("hh-notify@.service", "tools.hh.failure_notify %i"),
    ):
        unit = parse(name, units[name])
        assert unit["Service"]["Type"] == "oneshot"
        assert "--clean-env --source /slack:SLACK_BOT_TOKEN -- " in unit["Service"]["ExecStart"]
        assert unit["Service"]["ExecStart"].endswith(f" -m {cmd}")
        assert "SLACK_APP_TOKEN" not in units[name]
    timer = parse("hh-watchdog.timer", units["hh-watchdog.timer"])
    assert timer["Timer"]["OnCalendar"] == "*-*-* *:00/5:00"
    assert timer["Timer"].getboolean("Persistent")
    assert timer["Install"]["WantedBy"] == "timers.target"


def test_print_units_exposes_watchdog_and_failure_notify():
    assert_watchdog_units(print_units())


def test_listener_module_entry_point_starts_and_refuses_without_tokens(tmp_path):
    # Given no secrets are injected (HOME points at an empty state dir)
    # When the listener module starts the way the unit runs it
    # Then it exits with the named startup failure, not an import error.
    proc = subprocess.run(
        [sys.executable, "-m", "tools.hh.listener"],
        capture_output=True, text=True, cwd=REPO_ROOT, timeout=60,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": str(REPO_ROOT)},
    )
    assert proc.returncode == 2
    assert "SecretError" in proc.stderr
    assert "Traceback" not in proc.stderr and "ModuleNotFoundError" not in proc.stderr


def test_wrapup_module_entry_point_imports_from_repo_root(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-c", "import tools.hh.wrapup, tools.hh.listener"],
        capture_output=True, text=True, cwd=REPO_ROOT, timeout=60,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": str(REPO_ROOT)},
    )
    assert proc.returncode == 0, proc.stderr


# --- the full script against a temp HOME and a temp repo ----------------------


def make_temp_repo(tmp_path: pathlib.Path) -> pathlib.Path:
    """A committed git repo containing tools/hh, plus stub executables."""
    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    shutil.copytree(REPO_ROOT / "tools" / "hh", repo / "tools" / "hh")
    shutil.copy2(REPO_ROOT / "tools" / "hw_secrets.py", repo / "tools")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "tools"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "hh"],
                   cwd=repo, check=True)
    return repo


def stub_environment(home: pathlib.Path) -> None:
    """claude/hw-run/hw-secrets on the unit PATH; a stub venv (no network)."""
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    for name in ("claude", "hw-run", "hw-secrets", "systemctl"):
        stub = local_bin / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    venv_bin = home / ".local" / "share" / "hh" / "venv" / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    for name in ("python", "pip"):
        stub = venv_bin / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)


def run_install(repo: pathlib.Path, home: pathlib.Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(repo / "tools" / "hh" / "install.sh")],
        capture_output=True, text=True, timeout=120, check=False,
        env={"PATH": f"{home / '.local' / 'bin'}:/usr/bin:/bin", "HOME": str(home),
             "XDG_RUNTIME_DIR": str(home / "xdg-unavailable")},
    )


def test_install_exports_committed_head_and_repoints_current(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    repo = make_temp_repo(tmp_path)
    stub_environment(home)
    proc = run_install(repo, home)
    assert proc.returncode == 0, proc.stderr
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                         capture_output=True, text=True, check=True).stdout.strip()
    release = home / ".local" / "share" / "hh" / "releases" / sha[:12]
    # The release holds the committed tools/hh, and current points at it.
    assert (release / "tools" / "hh" / "listener.py").is_file()
    assert (release / "tools" / "hw_secrets.py").is_file()
    current = home / ".local" / "share" / "hh" / "current"
    assert current.is_symlink()
    assert os.path.realpath(current) == str(release)
    # Both units reference the stable path, not the repo checkout.
    for name in ("hh-listener.service", "hh-wrapup.service"):
        body = (home / ".config" / "systemd" / "user" / name).read_text()
        assert f"WorkingDirectory={current}" in body
        assert f"Environment=PYTHONPATH={current}" in body
    listener = (home / ".config" / "systemd" / "user" / "hh-listener.service").read_text()
    assert "Restart=always" in listener
    units = {p.name: p.read_text() for p in (home / ".config" / "systemd" / "user").iterdir()}
    assert_watchdog_units(units)
    assert "systemctl --user enable --now hh-watchdog.timer" in proc.stdout


def test_install_refuses_a_dirty_tree(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    repo = make_temp_repo(tmp_path)
    stub_environment(home)
    (repo / "tools" / "hh" / "routes.toml").write_text("# локальная правка\n")
    pip = home / ".local" / "share" / "hh" / "venv" / "bin" / "pip"
    marker = home / "pip-was-run"
    pip.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    say = repo / "tools" / "hh" / "hh-say"
    say.chmod(0o644)
    before = {p.relative_to(home): (p.stat().st_mode, p.read_bytes() if p.is_file() else None)
              for p in home.rglob('*')}
    proc = run_install(repo, home)
    assert proc.returncode != 0
    assert "грязное" in (proc.stderr + proc.stdout)
    after = {p.relative_to(home): (p.stat().st_mode, p.read_bytes() if p.is_file() else None)
             for p in home.rglob('*')}
    assert not marker.exists()
    assert after == before
    assert say.stat().st_mode & 0o777 == 0o644
    # Nothing was installed: no release, no current symlink.
    assert not (home / ".local" / "share" / "hh" / "current").exists()
    assert not (home / ".local" / "share" / "hh" / "releases").exists()


def test_install_prunes_old_releases_but_keeps_five_and_current(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    repo = make_temp_repo(tmp_path)
    stub_environment(home)
    assert run_install(repo, home).returncode == 0
    releases = home / ".local" / "share" / "hh" / "releases"
    current_target = pathlib.Path(os.path.realpath(releases.parent / "current"))
    # Seven stale releases, each older than the fresh current one.
    for index in range(7):
        stale = releases / f"deadbeef000{index}"
        stale.mkdir()
        (stale / "tools").mkdir()
    import time
    time.sleep(0.01)
    current_target.touch()
    assert run_install(repo, home).returncode == 0, "second install"
    left = sorted(path.name for path in releases.iterdir())
    # At most 5 by mtime plus current; the 7 stale ones cannot all survive.
    assert len(left) <= 6
    assert current_target.name in left
    assert len([name for name in left if name.startswith("deadbeef")]) <= 4
