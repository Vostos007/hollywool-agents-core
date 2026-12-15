"""Реестр проб: открыть со сроком, закрыть с итогом, показать просроченные."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hw_probes  # noqa: E402


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return tmp_path / "state" / "hw-probes" / "probes.jsonl"


def test_open_close_and_list(log, capsys):
    assert hw_probes.main(["open", "pilot-1", "--owner", "claude", "--due", "2099-01-01",
                           "--what", "порог: −20% токенов"]) == 0
    assert log.stat().st_mode & 0o777 == 0o600 and log.parent.stat().st_mode & 0o777 == 0o700
    assert hw_probes.main(["close", "pilot-1", "--result", "failed", "--note", "не дало"]) == 0
    probes = hw_probes.fold(hw_probes.read_events())
    assert probes["pilot-1"]["result"] == "failed" and probes["pilot-1"]["due"] == "2099-01-01"
    assert "закрыта pilot-1: failed" in capsys.readouterr().out
    hw_probes.main(["list"])
    assert "pilot-1 · claude · срок 2099-01-01 · закрыта" in capsys.readouterr().out


def test_late_close_is_marked_and_overdue_listed(log, capsys):
    hw_probes.main(["open", "old", "--owner", "x", "--due", "2000-01-01", "--what", "w"])
    hw_probes.main(["list"])
    assert "ПРОСРОЧЕНА" in capsys.readouterr().out
    hw_probes.main(["close", "old", "--result", "helped"])
    assert "(позже срока)" in capsys.readouterr().out


def test_refuses_double_open_and_close_of_unknown_or_closed(log):
    assert hw_probes.main(["open", "a", "--owner", "x", "--due", "2099-01-01", "--what", "w"]) == 0
    assert hw_probes.main(["open", "a", "--owner", "x", "--due", "2099-01-01", "--what", "w"]) == 1
    assert hw_probes.main(["close", "nope", "--result", "failed"]) == 1
    assert hw_probes.main(["close", "a", "--result", "failed"]) == 0
    assert hw_probes.main(["close", "a", "--result", "helped"]) == 1
    # a closed probe may be reopened as a new attempt
    assert hw_probes.main(["open", "a", "--owner", "x", "--due", "2099-02-01", "--what", "w2"]) == 0
    assert hw_probes.fold(hw_probes.read_events())["a"]["closed"] is None
    assert len(log.read_text().splitlines()) == 3  # refusals write nothing


@pytest.mark.parametrize("argv", [
    ["open", "Bad id", "--owner", "x", "--due", "2099-01-01", "--what", "w"],
    ["open", "a", "--owner", "x", "--due", "01.01.2099", "--what", "w"],
    ["close", "a", "--result", "maybe"],
])
def test_bad_input_is_rejected(log, argv):
    with pytest.raises(SystemExit) as exc:
        hw_probes.main(argv)
    assert exc.value.code == 2 and not log.exists()


def test_missing_registry_is_none_and_broken_lines_skipped(log):
    assert hw_probes.read_events() is None
    log.parent.mkdir(parents=True)
    log.write_text('garbage\n[1]\n{"kind": "open", "id": "a", "due": "2099-01-01"}\n')
    assert [row["id"] for row in hw_probes.read_events()] == ["a"]


def test_symlinked_registry_is_not_followed(log, tmp_path):
    log.parent.mkdir(parents=True, mode=0o700)
    target = tmp_path / "elsewhere"
    log.symlink_to(target)
    with pytest.raises(OSError):
        hw_probes.main(["open", "a", "--owner", "x", "--due", "2099-01-01", "--what", "w"])
    assert not target.exists()


def test_shared_directory_is_refused(log):
    log.parent.mkdir(parents=True)
    log.parent.chmod(0o777)
    with pytest.raises(SystemExit, match="небезопасный"):
        hw_probes.main(["open", "a", "--owner", "x", "--due", "2099-01-01", "--what", "w"])


def test_fifo_registry_is_refused_without_hanging(log):
    import os
    log.parent.mkdir(parents=True, mode=0o700)
    os.mkfifo(log, 0o600)
    with pytest.raises(OSError):
        hw_probes.main(["open", "a", "--owner", "x", "--due", "2099-01-01", "--what", "w"])
    with pytest.raises(OSError):
        hw_probes.read_events()


def test_existing_loose_mode_is_tightened(log):
    log.parent.mkdir(parents=True, mode=0o700)
    log.write_text("")
    log.chmod(0o644)
    assert hw_probes.main(["open", "a", "--owner", "x", "--due", "2099-01-01", "--what", "w"]) == 0
    assert log.stat().st_mode & 0o777 == 0o600


def test_due_today_is_not_overdue():
    assert hw_probes.overdue({"closed": None, "due": "2026-12-12"}, "2026-12-12") is False
    assert hw_probes.overdue({"closed": None, "due": "2026-12-11"}, "2026-12-12") is True
