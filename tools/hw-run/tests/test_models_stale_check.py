"""Exercise the launcher with synthetic catalogs and a private test home."""
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import models_stale_check as launcher
from check_roster_live import COMMANDS
from models_stale import read_state


OUTPUT = {
    "pi": "acme wig-6 description",
    "opencode2": "acme/wig-6",
    "cursor-agent": "wig-6 - description",
    "agy": "wig-6\tdescription",
    "codex": "codex-cli 1.2.3 (build 4.5.6)",
    "codex-refresh": "",
}
LAUNCH = {
    "pi": "pi --provider acme --model wig-6",
    "opencode2": "opencode2 --model acme/wig-6",
    **{cli: f"{cli} --model wig-6" for cli in ("cursor-agent", "agy", "codex")},
}


@pytest.fixture
def fake_catalogs(monkeypatch, tmp_path):
    commands = {**COMMANDS, "codex": ["codex", "--version"]}
    failures = {}
    calls = []

    class FakeProc:
        """Фейковый запущенный процесс: вывод и исход — из wait, как у настоящего."""

        def __init__(self, cli, stdout, stderr, failure):
            self.argv = [cli]
            self.pid = 0  # таймаут-убийство не тестируется здесь; start_ticks(0) — None
            self.stdout, self.stderr, self.failure = stdout, stderr, failure
            self.returncode = 0
            self.waits = []

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            if not self.waits:
                assert 0 < timeout < 45  # ожид срезами (заметка 3): флаг SIGTERM виден до таймаута
            self.waits.append(timeout)  # дальше может быть грейс убийства группы
            self.stdout.write(OUTPUT[self.argv[0]].encode())
            self.stderr.write(b"private child stderr")
            if isinstance(self.failure, Exception):
                raise self.failure
            self.returncode = self.failure
            return self.failure

    def popen(argv, *, stdin, stdout, stderr, start_new_session):
        # обновление общего кэша codex (codex debug models) — отдельная запись в calls
        cli = "codex-refresh" if argv == ["codex", "debug", "models"] else argv[0]
        calls.append(cli)
        assert cli == "codex-refresh" or argv == commands[cli]
        assert stdin == subprocess.DEVNULL and start_new_session is True
        assert stat.S_ISREG(os.fstat(stdout.fileno()).st_mode)
        assert stat.S_ISREG(os.fstat(stderr.fileno()).st_mode)
        failure = failures.get(cli, 0)
        if isinstance(failure, FileNotFoundError):
            raise failure
        return FakeProc(cli, stdout, stderr, failure)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("CODEX_HOME", raising=False)  # кэш — только из tmp_path
    cache = tmp_path / ".codex" / "models_cache.json"
    cache.parent.mkdir()
    cache.write_text(json.dumps({
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "client_version": "1.2.3",
        "models": [{"slug": "wig-6"}],
    }))
    monkeypatch.setattr(launcher, "roster_entries", lambda: [
        {"id": cli, "launch": launch} for cli, launch in LAUNCH.items()
    ])
    return calls, failures


def test_write_reads_all_catalogs(fake_catalogs, tmp_path, capsys):
    path = tmp_path / "state.json"
    assert launcher.main(["--write", str(path)]) == 0
    assert set(fake_catalogs[0]) == LAUNCH.keys()
    state = read_state(path)
    assert {row["lane"]: row["state"] for row in state["lanes"]} == dict.fromkeys(LAUNCH, "current")
    assert state["catalog_metadata"]["codex"]["installed_version"] == "1.2.3"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    out, err = capsys.readouterr()
    assert "устаревших не найдено среди 5 сравнённых" in out
    assert "description" not in out and "build" not in out and not err


@pytest.mark.parametrize(("cli", "failure", "reason"), [
    ("pi", FileNotFoundError("private"), "not_found"),
    ("pi", subprocess.TimeoutExpired(["pi"], 45), "timeout"),
    ("pi", 7, "exit_7"),
    ("pi", PermissionError("private"), "os_error"),
    ("codex", 7, "exit_7"),
])
def test_catalog_failure_is_not_report_failure(fake_catalogs, tmp_path, capsys, cli, failure, reason):
    fake_catalogs[1][cli] = failure
    path = tmp_path / "state.json"
    assert launcher.main(["--write", str(path)]) == 0
    assert read_state(path)["catalog_metadata"][cli]["reason"] == reason
    assert f"каталоги не прочитаны: {cli} ({reason})" in capsys.readouterr().out


def test_report_failure_does_not_write(fake_catalogs, monkeypatch, tmp_path, capsys):
    def fail(*args):
        raise ValueError("private")

    monkeypatch.setattr(launcher, "stale_report", fail)
    path = tmp_path / "state.json"
    assert launcher.main(["--write", str(path)]) == 1
    assert not path.exists()
    assert "report_failed" in capsys.readouterr().out


def test_temporary_report_is_removed(fake_catalogs, monkeypatch, tmp_path, capsys):
    original = launcher.tempfile.TemporaryDirectory
    monkeypatch.setattr(launcher.tempfile, "TemporaryDirectory", lambda: original(dir=tmp_path))
    assert launcher.main([]) == 0
    assert "устаревших не найдено" in capsys.readouterr().out
    assert sorted(p.name for p in tmp_path.iterdir()) == [".codex"]


def test_broken_pipe(fake_catalogs, monkeypatch, capsys):
    def closed(*args, **kwargs):
        raise BrokenPipeError

    monkeypatch.setattr(launcher, "print", closed, raising=False)
    assert launcher.main([]) == 1
    assert not capsys.readouterr().err


def test_unwritable_state_returns_one_without_traceback(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(launcher, "_collect_catalogs", lambda: ({}, {}))
    monkeypatch.setattr(launcher, "roster_entries", lambda: [])

    def refuse(*args, **kwargs):
        raise OSError("read-only")

    monkeypatch.setattr(launcher, "write_stale_json", refuse)
    assert launcher.main(["--write", str(tmp_path / "s.json")]) == 1
    assert "не записан (OSError)" in capsys.readouterr().out


def test_wrapper_version_line_is_not_taken_for_codex(fake_catalogs, monkeypatch):
    monkeypatch.setitem(OUTPUT, "codex", "wrapper version 1.2.3\ncodex-cli 2.0.0")
    catalogs, metadata = launcher._collect_catalogs()
    assert "codex" not in catalogs  # кэш 1.2.3 не совпадает с программой 2.0.0


def test_cache_of_other_version_asks_installed_codex_to_refresh(fake_catalogs, monkeypatch):
    """Кэш записан другой версией (долгая сессия старой программы): установленная версия
    один раз обновляет его. Поддельное обновление кэш не меняет, поэтому отказ остаётся."""
    monkeypatch.setitem(OUTPUT, "codex", "codex-cli 2.0.0")
    catalogs, metadata = launcher._collect_catalogs()
    assert fake_catalogs[0].count("codex-refresh") == 1
    assert "codex" not in catalogs and metadata["codex"]["reason"] == "cache_client_mismatch"


def test_codex_cache_is_read_from_codex_home(fake_catalogs, monkeypatch, tmp_path):
    """Кэш берётся там же, где его обновляет codex: CODEX_HOME, а не только ~/.codex."""
    home = tmp_path / "other-codex-home"
    home.mkdir()
    (home / "models_cache.json").write_text(json.dumps({
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "client_version": "1.2.3", "models": [{"slug": "wig-7"}]}))
    monkeypatch.setenv("CODEX_HOME", str(home))
    catalogs, _ = launcher._collect_catalogs()
    assert catalogs["codex"] == {"wig-7"}


def test_cache_of_installed_version_is_not_refreshed(fake_catalogs):
    catalogs, _ = launcher._collect_catalogs()
    assert "codex-refresh" not in fake_catalogs[0] and catalogs["codex"] == {"wig-6"}


def test_two_codex_version_lines_leave_version_unread(fake_catalogs, monkeypatch):
    monkeypatch.setitem(OUTPUT, "codex", "codex-cli 1.2.3\ncodex-cli 1.2.3")
    catalogs, metadata = launcher._collect_catalogs()
    assert "codex" not in catalogs


def test_missing_roster_returns_one_without_path(tmp_path, monkeypatch, capsys):
    secret_path = tmp_path / "private-roster-name.yaml"

    def missing():
        raise FileNotFoundError(2, "No such file", str(secret_path))

    monkeypatch.setattr(launcher, "_collect_catalogs", lambda: ({}, {}))
    monkeypatch.setattr(launcher, "roster_entries", missing)
    assert launcher.main([]) == 1
    captured = capsys.readouterr()
    assert "не составлен (FileNotFoundError)" in captured.out
    assert "private-roster-name" not in captured.out + captured.err


def test_tempdir_failure_returns_one(monkeypatch, capsys):
    monkeypatch.setattr(launcher, "_collect_catalogs", lambda: ({}, {}))
    monkeypatch.setattr(launcher, "roster_entries", lambda: [])

    def refuse():
        raise OSError("no temp dir")

    monkeypatch.setattr(launcher.tempfile, "TemporaryDirectory", refuse)
    assert launcher.main([]) == 1
    assert "не составлен (OSError)" in capsys.readouterr().out


def test_four_part_codex_version_is_not_taken(fake_catalogs, monkeypatch):
    monkeypatch.setitem(OUTPUT, "codex", "codex-cli 1.2.3.4")
    catalogs, metadata = launcher._collect_catalogs()
    assert "codex" not in catalogs


def test_summary_is_read_from_own_copy_not_from_path(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "_collect_catalogs", lambda: ({}, {}))
    monkeypatch.setattr(launcher, "roster_entries", lambda: [])
    seen = []
    real_read = launcher.read_state
    monkeypatch.setattr(launcher, "read_state", lambda path: seen.append(Path(path)) or real_read(path))
    target = tmp_path / "s.json"
    assert launcher.main(["--write", str(target)]) == 0
    assert target.exists() and seen and seen[0] != target


def test_error_line_into_closed_pipe_returns_one(monkeypatch):
    def missing():
        raise FileNotFoundError(2, "No such file", "private-roster-name.yaml")

    def closed(*args, **kwargs):
        raise BrokenPipeError

    monkeypatch.setattr(launcher, "_collect_catalogs", lambda: ({}, {}))
    monkeypatch.setattr(launcher, "roster_entries", missing)
    monkeypatch.setattr(launcher, "print", closed, raising=False)
    assert launcher.main([]) == 1


def test_stdout_closed_before_start_returns_one(monkeypatch):
    monkeypatch.setattr(launcher, "_collect_catalogs", lambda: ({}, {}))
    monkeypatch.setattr(launcher, "roster_entries", lambda: [])
    monkeypatch.setattr(launcher.sys, "stdout", None)
    assert launcher.main([]) == 1


def test_provider_label_with_newline_is_hidden():
    import models_stale
    rows = [{"cli": "pi", "provider": "acme\n/etc/x"}, {"cli": "pi", "provider": "beta"}]
    assert models_stale._programs(rows, {"pi": {"acme\n/etc/x", "beta"}}) == ["pi/?", "pi/beta"]


def test_suffixed_codex_version_is_not_taken(fake_catalogs, monkeypatch):
    monkeypatch.setitem(OUTPUT, "codex", "codex-cli 1.2.3alpha")
    catalogs, metadata = launcher._collect_catalogs()
    assert "codex" not in catalogs


def test_summary_formatting_failure_returns_one(monkeypatch, capsys):
    monkeypatch.setattr(launcher, "_collect_catalogs", lambda: ({}, {}))
    monkeypatch.setattr(launcher, "roster_entries", lambda: [])

    def broken(data, now):
        raise KeyError("families")

    monkeypatch.setattr(launcher, "_dated_block_lines", broken)
    assert launcher.main([]) == 1
    assert "не составлен (KeyError)" in capsys.readouterr().out


def test_ascii_stdout_returns_one(monkeypatch):
    monkeypatch.setattr(launcher, "_collect_catalogs", lambda: ({}, {}))
    monkeypatch.setattr(launcher, "roster_entries", lambda: [])

    def ascii_only(*args, **kwargs):
        " ".join(map(str, args)).encode("ascii")

    monkeypatch.setattr(launcher, "print", ascii_only, raising=False)
    assert launcher.main([]) == 1
