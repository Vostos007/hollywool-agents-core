"""Recovery contract. Small, isolated pytest processes, no repository suites or network."""

import importlib.util
import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/checks/nightly_progress.py"


def run(root, *args, context="night-A"):
    code = (
        "import runpy,sys,pytest;"
        "progress=runpy.run_path(sys.argv[1])['Progress'](sys.argv[2],sys.argv[3],sys.argv[4]);"
        "sys.exit(pytest.main(sys.argv[5:], plugins=[progress]))"
    )
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            code,
            str(SCRIPT),
            context,
            str(root / "prior"),
            str(root / "journal"),
            "-q",
            "-p",
            "no:cacheprovider",
            "test_example.py",
            *args,
        ],
        cwd=root,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


SAMPLE = """
import os
from pathlib import Path

def visit(n):
    with open('visits','a') as f:
        print(n,file=f)

def test_first():
    visit(1)

def test_stopped():
    visit(2)
    if not Path('once').exists():
        Path('once').touch()
        os._exit(73)

def test_last():
    visit(3)
"""


def interrupt(root, sample=SAMPLE):
    (root / "test_example.py").write_text(sample)
    process = run(root)
    assert process.returncode == 73, process.stderr
    (root / "journal").replace(root / "prior")


def test_crash_restarts_only_unfinished_cases(tmp_path):
    interrupt(tmp_path)
    assert b"test_first" not in (tmp_path / "prior").read_bytes()
    result = run(tmp_path)
    assert result.returncode == 0, result.stdout
    assert (tmp_path / "visits").read_text().split() == list("1223")
    assert "restored=1" in result.stdout


@pytest.mark.parametrize("reason", ["context", "plan", "corrupt", "duplicate"])
def test_invalid_progress_cannot_suppress_a_test(tmp_path, reason):
    interrupt(tmp_path)
    prior = tmp_path / "prior"
    if reason == "corrupt":
        prior.write_bytes(prior.read_bytes()[:-15] + b"bad\n")
    if reason == "duplicate":
        prior.write_bytes(prior.read_bytes() + prior.read_bytes().splitlines(True)[-1])
    if reason == "plan":
        with (tmp_path / "test_example.py").open("a") as out:
            out.write("\ndef test_extra(): pass\n")
    result = run(tmp_path, context="night-B" if reason == "context" else "night-A")
    assert result.returncode == 0, result.stdout
    assert (tmp_path / "visits").read_text().split() == list("12123")


def test_failed_teardown_is_never_counted(tmp_path):
    interrupt(
        tmp_path,
        SAMPLE
        + """
def teardown_function(function):
    if function.__name__ == 'test_first':
        raise RuntimeError('teardown failed')
""",
    )
    result = run(tmp_path)
    assert result.returncode == 1
    assert (tmp_path / "visits").read_text().split() == list("12123")


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPT.with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def dispatch(monkeypatch):
    for key, value in {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY_ID": "42",
        "GITHUB_RUN_ID": "22",
        "GITHUB_SHA": "a" * 40,
        "GITHUB_WORKFLOW_REF": "demo/nightly@main",
        "HW_PROGRESS_POOL": "self-hosted",
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
    }.items():
        monkeypatch.setenv(key, value)


def test_plan_identity_excludes_only_attempt_number(monkeypatch):
    progress = load("nightly_progress")
    dispatch(monkeypatch)
    first = progress.identity("1/2")
    assert first and first != progress.identity("2/2")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    assert first == progress.identity("1/2")
    for key in [
        "GITHUB_SHA",
        "GITHUB_REPOSITORY_ID",
        "GITHUB_RUN_ID",
        "HW_PROGRESS_POOL",
    ]:
        with monkeypatch.context() as m:
            m.setenv(key, "changed")
            assert progress.identity("1/2") != first
    monkeypatch.delenv("GITHUB_RUN_ID")
    assert progress.identity("1/2") is None


def driver(monkeypatch, tmp_path):
    module = load("run_nightly_tests")
    monkeypatch.setenv("PYTHONPATH", ".")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.delenv("HW_NIGHTLY_FORCE_OWNER", raising=False)
    monkeypatch.delenv("HW_RUNNER_KIND", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    dispatch(monkeypatch)
    monkeypatch.setattr(module, "shard_files", lambda spec: ["test_example.py"])
    monkeypatch.setattr(module, "in_night_window", lambda: True)
    monkeypatch.setattr(module, "remaining_seconds", lambda: 6 * 3600)
    monkeypatch.chdir(tmp_path)
    return module


def test_actual_command_resumes_once_after_execution_limit(tmp_path, monkeypatch):
    module = driver(monkeypatch, tmp_path)
    (tmp_path / "test_example.py").write_text(SAMPLE)
    calls = []

    def permit(kind, cmd, **kw):
        assert kind == "tests" and not kw.get("urgent")
        calls.append(kw)
        # Simulate the permitted hour on the small fixture only.
        cmd = [
            s.replace("h = datetime.now(ZoneInfo('Europe/Paris')).hour", "h = 1")
            for s in cmd
        ]
        run = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30, check=False
        )
        if len(calls) == 1:
            assert run.returncode == 73, run.stderr
            kw["stats"].update(run_s=kw["max_runtime_s"], clean=True)
            return 124, False
        kw["stats"]["clean"] = True
        assert run.returncode == 0, (run.stdout, run.stderr)
        assert "restored=1" in run.stdout
        return run.returncode, False

    monkeypatch.setattr(module.hw_permit, "run_result", permit)
    assert module.main(["--shard", "1/2", "--progress-dir", "progress"]) == 0
    assert len(calls) == 2
    assert "Execution timed out" in (tmp_path / "summary").read_text()
    assert (tmp_path / "visits").read_text().split() == list("1223")


@pytest.mark.parametrize("kind, hour, allowed", [
    ("github-hosted", 14, True),    # облако: день не отказ
    (None, 1, True),                # свой сервер: ночь — как прежде
    (None, 14, False),              # свой сервер: день — отказ
    ("GitHub-Hosted", 14, False),   # похожее значение окно не снимает
    ("github-hosted ", 14, False),  # похоже, но с пробелом — окно в силе
])
def test_child_window_after_the_slot_wait_follows_runner_kind(tmp_path, monkeypatch, kind, hour, allowed):
    """Ребёнок решает окно после ожидания слота тем же правилом: ровно 'github-hosted' снимает отказ."""
    module = driver(monkeypatch, tmp_path)
    if kind is not None:
        monkeypatch.setenv("HW_RUNNER_KIND", kind)
    (tmp_path / "test_example.py").write_text(SAMPLE)
    (tmp_path / "once").touch()
    seen = []

    def permit(kind_, cmd, **kw):
        cmd = [s.replace("h = datetime.now(ZoneInfo('Europe/Paris')).hour", f"h = {hour}") for s in cmd]
        child = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        seen.append((child.returncode, child.stderr))
        kw["stats"].update(clean=True, run_s=1)
        return child.returncode, False

    monkeypatch.setattr(module.hw_permit, "run_result", permit)
    rc = module.main(["--shard", "1/2", "--progress-dir", "progress"])
    if allowed:
        assert rc == 0 and seen[0][0] == 0, seen[0]
        assert (tmp_path / "visits").read_text().split() == list("123")
    else:
        assert rc == 1 and seen[0][0] == 1, seen[0]
        assert "Остановлено после ожидания слота" in seen[0][1]


@pytest.mark.parametrize(
    "outcome",
    ["failure", "admission", "short124", "failure_before_limit", "late", "stalled", "pending", "no_cleanup_proof"],
)
def test_never_retry_a_failure_or_overrun_the_window(tmp_path, monkeypatch, outcome):
    module = driver(monkeypatch, tmp_path)
    calls = []

    def permit(kind, cmd, **kw):
        calls.append(kw)
        journal = tmp_path / "progress" / "part-1"
        journal.write_bytes(
            b"a" * 64
            + b"\n"
            + b"b" * 64
            + b" "
            + b"c" * 64
            + b"\n"
            + (b"FAILED\n" if outcome == "failure_before_limit" else b"")
        )
        if outcome == "stalled":
            import os

            os.utime(journal, (1, 1))
        if outcome == "late":
            monkeypatch.setattr(module, "remaining_seconds", lambda: 330)
        if outcome != "no_cleanup_proof":
            kw["stats"]["clean"] = outcome != "pending"
        kw["stats"].update(run_s=1 if outcome == "short124" else kw["max_runtime_s"])
        return (1 if outcome == "failure" else 124), outcome == "admission"

    monkeypatch.delenv("HW_NIGHTLY_FORCE_OWNER", raising=False)
    monkeypatch.setattr(module.hw_permit, "run_result", permit)
    assert module.main(["--shard", "1/2", "--progress-dir", "progress"]) != 0
    assert len(calls) == 1
    assert (tmp_path / "progress" / "progress.txt").exists() == (
        outcome in {"late", "stalled"}
    )


def test_torn_end_of_journal_preserves_previous_complete_case(tmp_path):
    interrupt(tmp_path)
    with (tmp_path / "prior").open("ab") as out:
        out.write(b"interrupted")
    assert run(tmp_path).returncode == 0
    assert (tmp_path / "visits").read_text().split() == list("1223")


def test_failure_before_interruption_is_visible_and_blocks_recovery(tmp_path):
    interrupt(tmp_path, SAMPLE.replace("visit(1)", "visit(1); assert False"))
    assert b"FAILED\n" in (tmp_path / "prior").read_bytes()
    assert load("run_nightly_tests").checkpoint(tmp_path / "prior") is None
    assert run(tmp_path).returncode == 1
    assert (tmp_path / "visits").read_text().split() == list("12123")


def test_retry_cannot_turn_a_complete_journal_into_an_empty_pass(tmp_path):
    (tmp_path / "test_example.py").write_text(SAMPLE)
    (tmp_path / "once").touch()
    assert run(tmp_path).returncode == 0
    (tmp_path / "journal").replace(tmp_path / "prior")
    assert run(tmp_path).returncode == 0
    assert (tmp_path / "visits").read_text().split() == list("123123")


@pytest.mark.parametrize("failure", ["disk_full", "short_write"])
def test_failed_journal_write_invalidates_the_entire_prefix(tmp_path, failure):
    from types import SimpleNamespace

    progress = load("nightly_progress")
    driver = load("run_nightly_tests")
    path = tmp_path / "part-1"
    plugin = progress.Progress("example", tmp_path / "missing", path)
    plugin.pytest_collection_finish(
        SimpleNamespace(
            items=[SimpleNamespace(nodeid=i) for i in ("first", "second")],
            testsfailed=0,
        )
    )
    plugin._commit(progress.digest("first"))
    assert driver.checkpoint(path)
    original = plugin.stream

    class BrokenStream:
        def write(self, data):
            if failure == "disk_full":
                raise OSError("no space left")
            return original.write(data[:2])

        def close(self):
            original.close()

        def fileno(self):
            return original.fileno()

    plugin.stream = BrokenStream()
    plugin.pytest_runtest_logreport(
        SimpleNamespace(
            nodeid="second",
            when="call",
            passed=False,
            failed=True,
        )
    )
    assert not driver.checkpoint(path)


def test_no_extra_slot_when_the_attempt_only_replayed_old_progress(
    tmp_path, monkeypatch
):
    module = driver(monkeypatch, tmp_path)
    root = tmp_path / "progress"
    (root / "previous").mkdir(parents=True)
    data = b"a" * 64 + b"\n" + b"b" * 64 + b" " + b"c" * 64 + b"\n"
    (root / "previous/progress.txt").write_bytes(data)
    calls = []

    def permit(kind, cmd, **kw):
        calls.append(kw)
        (root / "part-1").write_bytes(data)
        kw["stats"].update(run_s=kw["max_runtime_s"], clean=True)
        return 124, False

    monkeypatch.setattr(module.hw_permit, "run_result", permit)
    assert module.main(["--shard", "1/2", "--progress-dir", str(root)]) == 124
    assert len(calls) == 1
    assert (root / "progress.txt").read_bytes() == data


def test_unrecoverable_journal_error_stops_the_process(tmp_path):
    class Broken:
        def write(self, data):
            raise OSError("disk full")

        def fileno(self):
            raise OSError("cannot truncate")

    class ReadOnly:
        def unlink(self, missing_ok):
            raise OSError("read-only")

    progress = load("nightly_progress")
    plugin = progress.Progress("example", tmp_path / "prior", tmp_path / "part")
    plugin.stream = Broken()
    plugin.journal = ReadOnly()
    with pytest.raises(pytest.exit.Exception) as stopped:
        plugin._write(b"FAILED")
    assert stopped.value.returncode == 1


def test_first_failure_location_survives_interruption_without_test_arguments(tmp_path):
    source = SAMPLE.replace("visit(1)", "visit(1); assert False, 'private-message'")
    (tmp_path / "test_example.py").write_text(source)
    result = run(tmp_path)
    assert result.returncode == 73
    (notice,) = [line for line in result.stdout.splitlines() if "::error::" in line]
    assert notice.startswith("::error::")
    assert "test_example.py:" in notice and "phase=call" in notice
    assert load("nightly_progress").digest("test_example.py::test_first") in notice
    assert "private-message" not in notice and "test_first" not in notice
    assert load("run_nightly_tests").checkpoint(tmp_path / "journal") is None


def test_failure_notice_is_bounded_and_does_not_render_untrusted_location(tmp_path, capsys):
    from types import SimpleNamespace

    module = load("nightly_progress")
    plugin = module.Progress("example", tmp_path / "prior", tmp_path / "journal")
    for name in ("first", "second"):
        report = SimpleNamespace(
            nodeid=f"cases/test_demo.py::test_{name}[private-argument]",
            location=("bad\n::warning::private-path/test_fixture.py", 0, "private"),
            when="setup", passed=False, failed=True,
        )
        plugin.pytest_runtest_logreport(report)
    notice = capsys.readouterr().out
    assert len(notice.strip().splitlines()) == 1 and notice.count("::error::") == 1
    assert "private" not in notice and "::warning::" not in notice
    assert "phase=setup" in notice and "location=unknown" in notice
    assert module.digest("cases/test_demo.py::test_first[private-argument]") in notice


@pytest.mark.parametrize("signum", [signal.SIGKILL, signal.SIGTERM, signal.SIGHUP])
def test_killed_child_exports_completed_cases_for_fresh_attempt(tmp_path, monkeypatch, signum):
    """Use a real signal and the same journal transport as a workflow rerun."""
    module = driver(monkeypatch, tmp_path)
    sample = SAMPLE.replace("os._exit(73)", f"os.kill(os.getpid(), {int(signum)})")
    (tmp_path / "test_example.py").write_text(sample)
    codes = []

    def permit(kind, cmd, **kw):
        assert kind == "tests" and not kw.get("urgent")
        cmd = [s.replace("h = datetime.now(ZoneInfo('Europe/Paris')).hour", "h = 1") for s in cmd]
        child = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        codes.append(child.returncode)
        kw["stats"].update(clean=True, run_s=1)
        return child.returncode, False

    monkeypatch.setattr(module.hw_permit, "run_result", permit)
    args = ["--shard", "1/2", "--progress-dir"]
    assert module.main([*args, "first"]) == -signum
    assert codes == [-signum]
    previous = tmp_path / "second" / "previous"
    previous.mkdir(parents=True)
    (tmp_path / "first" / "progress.txt").replace(previous / "progress.txt")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    assert module.main([*args, "second"]) == 0
    assert codes == [-signum, 0]
    assert (tmp_path / "visits").read_text().split() == list("1223")

@pytest.mark.parametrize("rc", [129, 130, 143, -signal.SIGINT])
@pytest.mark.parametrize("clean", [True, False])
def test_parent_interruption_never_rearms_and_requires_cleanup(tmp_path, monkeypatch, rc, clean):
    module = driver(monkeypatch, tmp_path)
    calls = []

    def permit(kind, cmd, **kw):
        calls.append(kind)
        kw["stats"].update(clean=clean)
        (tmp_path / "progress" / "part-1").write_bytes(
            b"a" * 64 + b"\n" + b"b" * 64 + b" " + b"c" * 64 + b"\n"
        )
        return rc, False

    monkeypatch.setattr(module.hw_permit, "run_result", permit)
    assert module.main(["--shard", "1/2", "--progress-dir", "progress"]) == rc
    assert calls == ["tests"]
    assert (tmp_path / "progress" / "progress.txt").exists() == clean


def test_export_error_preserves_signal_and_existing_evidence(tmp_path, monkeypatch, capsys):
    module = driver(monkeypatch, tmp_path)
    progress = tmp_path / "progress"
    progress.mkdir()
    target = progress / "progress.txt"
    target.write_bytes(b"existing")

    def permit(kind, cmd, **kw):
        kw["stats"].update(clean=True)
        (progress / "part-1").write_bytes(b"a" * 64 + b"\n" + b"b" * 64 + b" " + b"c" * 64 + b"\n")
        return 143, False

    monkeypatch.setattr(module.hw_permit, "run_result", permit)
    assert module.main(["--shard", "1/2", "--progress-dir", "progress"]) == 143
    assert target.read_bytes() == b"existing"
    assert "Could not export progress" in capsys.readouterr().err


@pytest.mark.parametrize(("mode", "expected", "visits"), [
    ("flake", 0, "abaab"),
    ("persistent", 1, "aba"),
    ("order", 1, "abaab"),
    ("skipped", 1, "aba"),
    ("changed", 1, "ab"),
    ("no_cleanup", 1, "ab"),
    ("too_late", 1, "ab"),
])
def test_isolated_recheck_requires_complete_shard_confirmation(tmp_path, monkeypatch, mode, expected, visits):
    module = driver(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    source = tmp_path / "test_example.py"
    source.write_text("""
import pytest
from pathlib import Path
path = Path("visits")

def test_a():
    old = path.read_text() if path.exists() else ""
    path.write_text(old + "a")
    if old and MODE == "skipped":
        pytest.skip()
    assert old and MODE != "persistent"

def test_b():
    path.write_text(path.read_text() + "b")
    assert MODE != "order" or path.read_text() == "ab"
""".replace("MODE", repr(mode)))
    calls = []

    def permit(kind, cmd, **kw):
        assert kind == "tests" and not kw.get("urgent")
        calls.append(cmd)
        cmd = [s.replace("h = datetime.now(ZoneInfo('Europe/Paris')).hour", "h = 1") for s in cmd]
        child = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        kw["stats"].update(clean=mode != "no_cleanup")
        if mode == "too_late":
            monkeypatch.setattr(module, "remaining_seconds", lambda: 330)
        if mode == "changed" and len(calls) == 1:
            with source.open("a") as out:
                out.write("\ndef test_extra(): pass\n")
        return child.returncode, False

    monkeypatch.setattr(module.hw_permit, "run_result", permit)
    assert module.main(["--shard", "1/2", "--progress-dir", "progress"]) == expected
    assert (tmp_path / "visits").read_text() == visits
    assert not (tmp_path / "progress" / "progress.txt").exists()
    if expected == 0:
        assert "flaky" in (tmp_path / "summary").read_text()
        assert (tmp_path / "outputs").read_text().strip() == "recovered=true"
    else:
        assert not (tmp_path / "outputs").exists()
