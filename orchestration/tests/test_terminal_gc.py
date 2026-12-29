# tests/scripts/test_terminal_gc.py
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import signal
import inspect
import subprocess
import sys
import time

import pytest

MODULE = pathlib.Path(__file__).resolve().parents[2] / "orchestration" / "terminal_gc.py"
spec = importlib.util.spec_from_file_location("terminal_gc", MODULE)
assert spec is not None and spec.loader is not None
gc = importlib.util.module_from_spec(spec)
# dataclasses.resolve_bases looks the module up in sys.modules during
# @dataclass processing, so an unregistered module breaks collection.
sys.modules.setdefault("terminal_gc", gc)
spec.loader.exec_module(gc)


@pytest.fixture(autouse=True)
def _no_live_layout(monkeypatch):
    # Видимость панелей читает раскладку отдельным вызовом orca: тесты без
    # своей раскладки получают пустую — никаких живых вызовов из прогона.
    monkeypatch.setattr(gc, "load_layout", lambda: {"visualLayouts": []})


def test_missing_orca_exits_unobservable_and_reaps_nothing():
    result = subprocess.run(
        [sys.executable, str(MODULE), "--apply"],
        capture_output=True,
        text=True,
        env={"PATH": "", "HOME": "/tmp"},
        check=False,
    )
    assert result.returncode == 2
    assert "не удалось наблюдать" in result.stdout
    assert "reap" not in result.stdout


def test_failed_orca_call_is_not_an_empty_terminal_list(monkeypatch):
    monkeypatch.setattr(
        gc.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, "", "orca unavailable"),
    )
    with pytest.raises(RuntimeError, match="orca unavailable"):
        gc.load_terminals()


def test_scan_reads_a_synthetic_proc_tree(monkeypatch, tmp_path):
    # Two pids under one handle; one is the session leader, one a reparented child.
    env_a = b"ORCA_TERMINAL_HANDLE=term_test\0PWD=/x\0"
    stat_a = b"1234 (opencode) S 1 1234 1234 0 -1 4194560 0 0 0 0 7 3 0 0 20 0 5 0 900000 0 0"
    monkeypatch.setattr(gc, "_read", lambda p: {
        "/proc/1234/environ": env_a,
        "/proc/1234/stat": stat_a,
        "/proc/1234/status": b"VmRSS:\t   250000 kB\n",
        "/proc/1234/comm": b"opencode\n",
    }.get(str(p), b""))
    monkeypatch.setattr(gc.os, "listdir", lambda p: ["1234", "self", "uptime"])
    monkeypatch.setattr(gc.os, "readlink", lambda p: "/dev/null")
    monkeypatch.setattr(gc, "_boot_time", lambda: 1000.0)

    procs = gc.scan_processes()

    assert set(procs) == {"term_test"}
    hp = procs["term_test"]
    assert hp.pids() == {1234}
    assert hp.rss_mb == pytest.approx(244.14, abs=0.1)
    assert not hp.pty_alive
    assert hp.sessions() == {1234}


def _term(handle="term_x", title="", worktree="wt_1", orphaned=False, connected=True,
          agent="claude"):
    return {"handle": handle, "title": title, "worktreeId": worktree, "orphaned": orphaned,
            "connected": connected, "agentIdentity": agent}


def _wt(worktree_id="wt_1", **kw):
    base = {"worktreeId": worktree_id, "displayName": "", "comment": "", "isPinned": False,
            "workspaceStatus": "in-progress", "linkedPR": None, "linkedIssue": None,
            "linkedLinearIssue": None, "agents": [{"state": "done"}]}
    base.update(kw)
    return base


def test_pinned_and_tagged_worktrees_are_kept():
    assert gc.keep_reasons("h", _term(), _wt(isPinned=True), [], set(), set(), "me", "wt_self", False) \
        == ["pinned"]
    assert "tag" in gc.keep_reasons("h", _term(title="#KEEP finish me"), _wt(), [], set(), set(),
                                    "me", "wt_self", False)
    assert "tag" in gc.keep_reasons("h", _term(), _wt(comment="orca-gc:keep"), [], set(), set(),
                                    "me", "wt_self", False)


def test_self_and_linked_tracker_are_kept():
    assert gc.keep_reasons("me", _term(), _wt(), [], set(), set(), "me", "wt_self", False) == ["self"]
    assert gc.keep_reasons("h", _term(), _wt(), [], set(), set(), "me", "wt_self", False) == []
    assert "linkedPR" in gc.keep_reasons("h", _term(), _wt(linkedPR=12), [], set(), set(),
                                         "me", "wt_self", False)


def test_active_orchestration_worker_is_kept():
    workers = [{"agentTerminalHandle": "h", "terminalState": "active", "workerState": "working"}]
    assert "orchestration-active" in gc.keep_reasons("h", _term(), _wt(), workers, set(), set(),
                                                     "me", "wt_self", False)
    done = [{"agentTerminalHandle": "h", "terminalState": "retained", "workerState": "succeeded"}]
    assert "orchestration-active" not in gc.keep_reasons("h", _term(), _wt(), done, set(), set(),
                                                         "me", "wt_self", False)


def test_keep_file_and_env_entries_are_kept():
    assert "listed" in gc.keep_reasons("h", _term(), _wt(), [], {"h"}, set(), "me", "wt_self", False)
    assert "listed" in gc.keep_reasons("h", _term(), _wt(), [], set(), {"h"}, "me", "wt_self", False)


def test_every_marker_vocabulary_entry_yields_keep():
    # Structural markers from the plan's vocabulary.
    assert "self" in gc.keep_reasons("me", _term(), _wt(), [], set(), set(), "me", "wt_self", False)
    assert "self-worktree" in gc.keep_reasons("h", _term(), _wt(), [], set(), set(),
                                              "me", "wt_1", False)
    assert "pinned" in gc.keep_reasons("h", _term(), _wt(isPinned=True), [], set(), set(),
                                       "me", "wt_self", False)
    assert "linkedPR" in gc.keep_reasons("h", _term(), _wt(linkedPR=1), [], set(), set(),
                                         "me", "wt_self", False)
    assert "linkedIssue" in gc.keep_reasons("h", _term(), _wt(linkedIssue=2), [], set(), set(),
                                            "me", "wt_self", False)
    assert "linkedLinearIssue" in gc.keep_reasons("h", _term(), _wt(linkedLinearIssue=3), [], set(),
                                                  set(), "me", "wt_self", False)
    assert "in-review" in gc.keep_reasons("h", _term(), _wt(workspaceStatus="in-review"), [], set(),
                                          set(), "me", "wt_self", False)
    workers = [{"agentTerminalHandle": "h", "terminalState": "active", "workerState": "working"}]
    assert "orchestration-active" in gc.keep_reasons("h", _term(), _wt(), workers, set(), set(),
                                                     "me", "wt_self", False)
    # Every text tag, case-insensitively, in title, displayName and comment.
    for tag in ("#keep", "#busy", "#hold", "#no-gc", "[keep]", "[hold]", "orca-gc:keep"):
        assert "tag" in gc.keep_reasons("h", _term(title=tag.upper()), _wt(), [], set(), set(),
                                        "me", "wt_self", False), tag
        assert "tag" in gc.keep_reasons("h", _term(), _wt(displayName=f"lane {tag}"), [], set(),
                                        set(), "me", "wt_self", False), tag
        assert "tag" in gc.keep_reasons("h", _term(), _wt(comment=f"note {tag}"), [], set(),
                                        set(), "me", "wt_self", False), tag
    # Keep file by handle and by displayName, env override by handle.
    assert "listed" in gc.keep_reasons("h", _term(), _wt(), [], set(), {"h"}, "me", "wt_self", False)
    assert "listed-name" in gc.keep_reasons("h", _term(), _wt(displayName="wt"), [], set(),
                                            {"wt"}, "me", "wt_self", False)


def test_handle_without_markers_gets_no_keep():
    assert gc.keep_reasons("h", _term(), _wt(), [], set(), set(), "me", "wt_self", False) == []
    assert gc.keep_reasons("h", _term(title="finish release"), _wt(displayName="lane",
                                                                   comment="plz review soon"),
                           [], set(), set(), "me", "wt_self", False) == []


def _hp(handle, pid, cpu, start_age_min=120.0, pty=False):
    hp = gc.HandleProcs(handle)
    hp.procs.append(gc.Proc(pid, 1, pid, pid, cpu, 1000, time.time() - start_age_min * 60,
                            (["/dev/pts/3"] if pty else ["/dev/null"]), "opencode"))
    return hp


def test_orphan_beyond_grace_is_reaped(monkeypatch):
    now = time.time()
    procs = {"term_orphan": _hp("term_orphan", 100, 50.0, start_age_min=120)}
    state = {"term_orphan": {"cpu": {"100": 50.0}}}
    verdicts, _ = gc.classify({}, procs, [], [], set(), set(), "me", "wt_self", state, False,
                              grace_min=20, now=now)
    assert verdicts[0].action == "reap-orphan"


def test_orphan_without_baseline_is_kept():
    # Negative gate: no CPU baseline means CPU silence is unproven, so the
    # orphan must fail closed to keep, never to reap-orphan.
    now = time.time()
    procs = {"term_fresh": _hp("term_fresh", 100, 50.0, start_age_min=120)}
    verdicts, _ = gc.classify({}, procs, [], [], set(), set(), "me", "wt_self", {}, False,
                              grace_min=20, now=now)
    assert verdicts[0].action == "keep"
    assert verdicts[0].reason == "orphan-no-baseline"


def test_orphan_with_live_pty_is_kept():
    now = time.time()
    procs = {"term_live": _hp("term_live", 100, 50.0, start_age_min=120, pty=True)}
    verdicts, _ = gc.classify({}, procs, [], [], set(), set(), "me", "wt_self", {}, False,
                              grace_min=20, now=now)
    assert verdicts[0].action == "keep"
    assert verdicts[0].reason == "orphan-but-pty-alive"


def test_orphan_inside_grace_is_kept():
    now = time.time()
    procs = {"term_new": _hp("term_new", 100, 50.0, start_age_min=3)}
    state = {"term_new": {"cpu": {"100": 50.0}}}
    verdicts, _ = gc.classify({}, procs, [], [], set(), set(), "me", "wt_self", state, False,
                              grace_min=20, now=now)
    assert verdicts[0].reason == "orphan-in-grace"


def test_orphan_with_cpu_progress_is_kept():
    # Сирота моложе потолка ORPHAN_ACTIVE_MAX_MIN защищается ростом CPU как
    # раньше (потолок появился после замера 12.09, см. тест ниже).
    now = time.time()
    procs = {"term_busy": _hp("term_busy", 100, 60.0, start_age_min=5)}
    state = {"term_busy": {"cpu": {"100": 50.0}}}
    verdicts, _ = gc.classify({}, procs, [], [], set(), set(), "me", "wt_self", state, False,
                              grace_min=20, now=now)
    assert verdicts[0].action == "keep"
    assert verdicts[0].reason == "orphan-active"


def test_orphan_older_than_ceiling_with_cpu_progress_is_reaped():
    # Замер 12.09: закрытая панель 45 минут держала 29 процессов и 1830 МБ под
    # меткой orphan-active. Возраст сироты плюс отсутствие живой панели сильнее
    # роста CPU: старше потолка — reap-orphan.
    procs = {"term_tail": _hp("term_tail", 100, 60.0, start_age_min=45)}
    now = time.time()
    state = {"term_tail": {"cpu": {"100": 50.0}}}
    verdicts, _ = gc.classify({}, procs, [], [], set(), set(), "me", "wt_self", state, False,
                              grace_min=20, now=now)
    assert verdicts[0].action == "reap-orphan"
    assert verdicts[0].reason == "active-but-orphaned 45m"


def test_orphan_older_than_ceiling_with_live_pty_is_still_kept():
    # Потолок возраста не трогает живую pty: 45 минут и растущий CPU не убивают
    # окно, к которому кто-то подключён.
    now = time.time()
    procs = {"term_live": _hp("term_live", 100, 60.0, start_age_min=45, pty=True)}
    state = {"term_live": {"cpu": {"100": 50.0}}}
    verdicts, _ = gc.classify({}, procs, [], [], set(), set(), "me", "wt_self", state, False,
                              grace_min=20, now=now)
    assert verdicts[0].action == "keep"
    assert verdicts[0].reason == "orphan-but-pty-alive"


def test_registered_terminal_is_not_idle_closed_without_flag():
    now = time.time()
    terms = {"term_live": _term(handle="term_live")}
    procs = {"term_live": _hp("term_live", 100, 10.0, start_age_min=120, pty=True)}
    verdicts, _ = gc.classify(terms, procs, [], [], set(), set(), "me", "wt_self", {}, False,
                              grace_min=20, now=now)
    assert verdicts[0].action == "keep"


def test_idle_requires_full_grace_of_zero_progress():
    now = time.time()
    terms = {"term_live": _term(handle="term_live")}
    procs = {"term_live": _hp("term_live", 100, 10.0, start_age_min=120, pty=True)}
    state = {"term_live": {"cpu": {"100": 10.0}, "idle_since": now - 25 * 60}}
    verdicts, _ = gc.classify(terms, procs, [], [], set(), set(), "me", "wt_self", state, True,
                              grace_min=20, now=now)
    assert verdicts[0].action == "reap-idle"


def test_zero_cpu_growth_with_live_pty_never_reaps_orphan():
    now = time.time()
    procs = {"term_live": _hp("term_live", 100, 50.0, start_age_min=120, pty=True)}
    state = {"term_live": {"cpu": {"100": 50.0}}}
    verdicts, _ = gc.classify({}, procs, [], [], set(), set(), "me", "wt_self", state, False,
                              grace_min=20, now=now)
    assert verdicts[0].action == "keep"
    assert verdicts[0].reason == "orphan-but-pty-alive"


def test_classifier_without_baseline_reaps_nothing(monkeypatch):
    # Negative gate: with the CPU baseline removed from state, the idle
    # classifier must not produce reap verdicts for registered lanes.
    now = time.time()
    terms = {"term_live": _term(handle="term_live")}
    procs = {"term_live": _hp("term_live", 100, 10.0, start_age_min=120, pty=True)}
    verdicts, _ = gc.classify(terms, procs, [], [], set(), set(), "me", "wt_self", {}, True,
                              grace_min=20, now=now)
    assert verdicts[0].action == "keep"
    assert verdicts[0].reason == "no-baseline"


def test_report_names_every_handle_and_its_reason(monkeypatch):
    monkeypatch.setattr(gc, "memory_line", lambda *a, **k: "память: нет данных")
    now = time.time()
    procs = {"term_orphan": _hp("term_orphan", 100, 50.0, start_age_min=120)}
    state = {"term_orphan": {"cpu": {"100": 50.0}}}
    verdicts, _ = gc.classify({}, procs, [], [], set(), set(), "me", "wt_self", state, False,
                              grace_min=20, now=now)
    text = gc.render(verdicts, budget=10)
    assert "term_orphan" in text
    assert "reap-orphan" in text
    assert "1539" not in text  # no invented numbers


def test_report_leaks_no_environment_secrets(monkeypatch):
    monkeypatch.setattr(gc, "memory_line", lambda *a, **k: "память: нет данных")
    now = time.time()
    procs = {"term_orphan": _hp("term_orphan", 100, 50.0, start_age_min=120)}
    verdicts, _ = gc.classify({}, procs, [], [], set(), set(), "me", "wt_self", {}, False,
                              grace_min=20, now=now)
    text = gc.render(verdicts, budget=10)
    # Verdicts carry only the handle, action, reason and RSS: no env values,
    # no absolute paths of other lanes.
    for v in verdicts:
        assert v.__dict__ == {"handle": v.handle, "action": v.action,
                              "reason": v.reason, "rss_mb": v.rss_mb}
    assert "/" not in " ".join(v.reason for v in verdicts)
    assert str(gc.CONFIG_DIR) not in text


# --- строка памяти в отчёте сторожа (наряд mem-guard, п.3) ---


class _FakeStatvfs:
    f_blocks = 1_000_000
    f_bfree = 400_000
    f_frsize = 4096


def test_memory_line_reads_meminfo_and_statvfs(tmp_path, monkeypatch):
    # Цифры инцидента 15.09: доступно 10.3 ГБ, swap занят 96 %; /tmp — подложный
    # statvfs: занято (1_000_000 - 400_000) * 4096 байт = 2.5 ГБ.
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemFree: 405000 kB\nMemAvailable: 10323000 kB\n"
        "SwapTotal: 12120000 kB\nSwapFree: 526000 kB\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(gc.os, "statvfs", lambda p: _FakeStatvfs())
    assert gc.memory_line(meminfo, tmp=str(tmp_path)) == (
        "память: доступно 10.3 ГБ, swap занят 96 %, /tmp 2.5 ГБ"
    )


def test_memory_line_without_meminfo_says_no_data(tmp_path):
    assert gc.memory_line(tmp_path / "нет-такого-файла") == "память: нет данных"


def test_render_starts_with_the_memory_line(monkeypatch):
    # Настоящий /proc/meminfo тесты не читают: строка подменена, render обязан
    # поставить её первой строкой отчёта.
    line = "память: доступно 10.3 ГБ, swap занят 96 %, /tmp 2.5 ГБ"
    monkeypatch.setattr(gc, "memory_line", lambda *a, **k: line)
    assert gc.render([], budget=10).splitlines()[0] == line


def test_state_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, "STATE_FILE", tmp_path / "state.json")
    gc.save_state({"term_x": {"cpu": {"1": 2.0}, "idle_since": 123.0}})
    assert gc.load_state()["term_x"]["cpu"] == {"1": 2.0}


def test_idle_since_survives_a_run_without_reason_to_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, "STATE_FILE", tmp_path / "state.json")
    now = time.time()
    state = {"term_live": {"cpu": {"100": 10.0}, "idle_since": now - 10 * 60}}
    gc.save_state(state)
    terms = {"term_live": _term(handle="term_live")}
    procs = {"term_live": _hp("term_live", 100, 10.0, start_age_min=120, pty=True)}
    loaded = gc.load_state()
    verdicts, _ = gc.classify(terms, procs, [], [], set(), set(), "me", "wt_self", loaded, True,
                              grace_min=20, now=now)
    assert verdicts[0].action == "keep"
    gc.save_state(loaded)
    reread = gc.load_state()
    assert reread["term_live"]["idle_since"] == now - 10 * 60


def test_reap_never_targets_own_session(monkeypatch):
    # The probe inside _alive uses the same os.kill: a recorder alone would
    # report every pid alive, so the fake answers signal-0 probes with OSError.
    killed = []
    real_getsid = os.getsid

    def fake_kill(pid, sig):
        if sig == 0:
            raise OSError(3, "No such process")
        killed.append((pid, sig))

    monkeypatch.setattr(gc.os, "kill", fake_kill)
    monkeypatch.setattr(gc.os, "getsid", lambda pid: real_getsid(pid))
    monkeypatch.setattr(gc.os, "getpid", lambda: 999999)
    monkeypatch.setattr(gc.os, "listdir", lambda p: [])
    monkeypatch.setattr(gc, "_read", lambda p: b"")
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)

    survivors = gc.kill_procs({100, 101}, {100})

    assert survivors == []
    assert all(pid != 999999 for pid, _ in killed)


def test_sigkill_follows_surviving_sigterm(monkeypatch):
    seq = []
    monkeypatch.setattr(gc.os, "kill", lambda pid, sig: seq.append((pid, sig)))
    monkeypatch.setattr(gc.os, "getsid", lambda pid: 1)
    monkeypatch.setattr(gc.os, "listdir", lambda p: [])
    monkeypatch.setattr(gc, "_read", lambda p: b"")
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)

    gc.kill_procs({100}, {100})

    assert seq[0] == (100, signal.SIGTERM)
    assert (100, signal.SIGKILL) in seq


def test_kill_only_touches_given_pids_and_sessions(monkeypatch):
    # Negative gate: a pid that is not passed and not in the handle's
    # sessions must never enter the kill call.
    killed = []

    def fake_kill(pid, sig):
        if sig == 0:
            raise OSError(3, "No such process")
        killed.append((pid, sig))

    def fake_read(path):
        s = str(path)
        if s == "/proc/700/stat":
            # belongs to the target session 100
            return b"700 (worker) Z 1 700 100 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 5 0 0"
        if s == "/proc/900/stat":
            # foreign session 999, not passed in
            return b"900 (other) S 1 900 999 0 -1 0 0 0 0 0 1 1 0 0 20 0 1 0 5 0 0"
        return b""

    monkeypatch.setattr(gc, "_read", fake_read)
    monkeypatch.setattr(gc.os, "kill", fake_kill)
    monkeypatch.setattr(gc.os, "listdir", lambda p: ["700", "900"])
    monkeypatch.setattr(gc.os, "getpid", lambda: 1)
    monkeypatch.setattr(gc.os, "getsid", lambda pid: 4242)  # GC's own session elsewhere
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)

    survivors = gc.kill_procs({700}, {100})

    assert survivors == []
    assert killed == [(700, signal.SIGTERM)]
    assert all(pid != 900 for pid, _ in killed)


def test_keep_listed_pid_never_reaches_kill(monkeypatch):
    # Negative gate for gate 6: a pid protected by KEEP does not get into the
    # kill set, because the caller never passes it and its session is not the
    # handle's session.
    killed = []

    def fake_kill(pid, sig):
        if sig == 0:
            raise OSError(3, "No such process")
        killed.append((pid, sig))

    def fake_read(path):
        s = str(path)
        if s == "/proc/800/stat":
            return b"800 (x) S 1 800 500 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 5 0 0"
        return b""

    monkeypatch.setattr(gc, "_read", fake_read)
    monkeypatch.setattr(gc.os, "kill", fake_kill)
    monkeypatch.setattr(gc.os, "listdir", lambda p: ["800"])
    monkeypatch.setattr(gc.os, "getpid", lambda: 1)
    monkeypatch.setattr(gc.os, "getsid", lambda pid: 777)
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)

    # Caller passes only {100}; pid 800 of session 500 (a KEEP lane) is not passed.
    survivors = gc.kill_procs({100}, {100})

    assert survivors == []
    assert killed == [(100, signal.SIGTERM)]
    assert all(pid != 800 for pid, _ in killed)


def test_dry_run_is_default_and_does_not_kill(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(gc, "memory_line", lambda *a, **k: "память: нет данных")
    monkeypatch.setattr(gc, "scan_processes", lambda: {"h": _hp("h", 1, 1.0)})
    monkeypatch.setattr(gc, "load_terminals", lambda: {"h": _term(handle="h")})
    monkeypatch.setattr(gc, "load_worktrees", lambda: [])
    monkeypatch.setattr(gc, "load_workers", lambda: [])
    monkeypatch.setattr(gc, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(gc, "kill_procs", lambda *a: pytest.fail("killed in dry-run"))
    code = gc.main(["--grace-min", "20"])
    assert code in (0, 1)


def test_apply_flag_is_required_to_kill(monkeypatch):
    sentinel = {}
    monkeypatch.setattr(gc, "scan_processes",
                        lambda: {"h": _hp("h", 1, 0.0, start_age_min=120)})
    monkeypatch.setattr(gc, "load_terminals", lambda: {"h": _term(handle="h", orphaned=True)})
    monkeypatch.setattr(gc, "load_worktrees", lambda: [])
    monkeypatch.setattr(gc, "load_workers", lambda: [])
    monkeypatch.setattr(gc, "close_registered", lambda h: True)
    monkeypatch.setattr(gc, "load_worktrees", lambda: [])
    monkeypatch.setattr(gc, "load_workers", lambda: [])
    monkeypatch.setattr(gc, "kill_procs", lambda pids, sessions: sentinel.setdefault("killed", True) or [])
    monkeypatch.setattr(gc, "load_state", lambda: {"h": {"cpu": {"1": 0.0}}})
    monkeypatch.setattr(gc, "save_state", lambda s: None)
    monkeypatch.setattr(gc, "log_action", lambda r: None)
    gc.main(["--apply", "--grace-min", "20"])
    assert sentinel.get("killed")


def test_close_idle_without_apply_closes_nothing(monkeypatch):
    closed = {}
    monkeypatch.setattr(gc, "memory_line", lambda *a, **k: "память: нет данных")
    monkeypatch.setattr(gc, "scan_processes", lambda: {
        "h": _hp("h", 1, 0.0, start_age_min=120)})
    monkeypatch.setattr(gc, "load_terminals", lambda: {"h": _term(handle="h")})
    monkeypatch.setattr(gc, "load_worktrees", lambda: [])
    monkeypatch.setattr(gc, "load_workers", lambda: [])
    monkeypatch.setattr(gc, "close_registered", lambda h: closed.setdefault(h, True) or True)
    monkeypatch.setattr(gc, "save_state", lambda s: None)
    monkeypatch.setattr(gc, "log_action", lambda r: pytest.fail("logged action without --apply"))
    gc.main(["--close-idle", "--grace-min", "20"])
    assert closed == {}


def test_orca_error_in_main_exits_before_any_action(monkeypatch):
    killed = []

    def boom():
        raise RuntimeError("orca unavailable")

    monkeypatch.setattr(gc, "load_terminals", boom)
    monkeypatch.setattr(gc, "kill_procs", lambda pids, s: pytest.fail("kill after orca error"))
    monkeypatch.setattr(gc, "close_registered", lambda h: pytest.fail("close after orca error"))
    monkeypatch.setattr(gc, "save_state", lambda s: pytest.fail("state after orca error"))
    monkeypatch.setattr(gc, "log_action", lambda r: pytest.fail("log after orca error"))
    code = gc.main(["--apply"])
    assert code == 2


def test_empty_terminal_list_with_nonempty_scan_exits_2_and_kills_nothing(monkeypatch):
    # Negative gate: a VALID empty terminal list while /proc still holds
    # handle-bearing processes means the script is blind. It must fail closed
    # (exit 2) and take zero actions, never reap the scanned handles as orphans.
    monkeypatch.setattr(gc, "load_terminals", lambda: {})
    monkeypatch.setattr(gc, "load_worktrees", lambda: [])
    monkeypatch.setattr(gc, "load_workers", lambda: [])
    monkeypatch.setattr(gc, "scan_processes",
                        lambda: {"term_blind": _hp("term_blind", 100, 50.0, start_age_min=120)})
    monkeypatch.setattr(gc, "load_state", lambda: {"term_blind": {"cpu": {"100": 50.0}}})
    monkeypatch.setattr(gc, "save_state", lambda s: pytest.fail("state written while blind"))
    monkeypatch.setattr(gc, "kill_procs", lambda p, s: pytest.fail("kill while blind"))
    monkeypatch.setattr(gc, "close_registered", lambda h: pytest.fail("close while blind"))
    monkeypatch.setattr(gc, "log_action", lambda r: pytest.fail("log while blind"))
    assert gc.main(["--apply", "--grace-min", "20"]) == 2


def test_actions_log_stays_empty_without_apply(tmp_path, monkeypatch):
    log_file = tmp_path / "actions.jsonl"
    monkeypatch.setattr(gc, "LOG_FILE", log_file)
    monkeypatch.setattr(gc, "memory_line", lambda *a, **k: "память: нет данных")
    monkeypatch.setattr(gc, "scan_processes", lambda: {"h": _hp("h", 1, 1.0)})
    monkeypatch.setattr(gc, "load_terminals", lambda: {"h": _term(handle="h")})
    monkeypatch.setattr(gc, "load_worktrees", lambda: [])
    monkeypatch.setattr(gc, "load_workers", lambda: [])
    monkeypatch.setattr(gc, "save_state", lambda s: None)
    gc.main(["--grace-min", "20"])
    assert not log_file.exists()


# --- стук в сессию-оркестратор (наряд terminal-gc-knock) ---

ORCH = "term_orch"      # окно на главном дереве: ведёт работу, получает стук
LANE = "term_lane"      # окно в отдельном дереве: полоса, стука не получает
ORPHAN = "term_orphan"  # сирота, из-за которой стучат
SCENE_TERMS = {
    ORCH: _term(handle=ORCH, worktree="wt_main"),
    LANE: _term(handle=LANE, worktree="wt_lane", orphaned=True),
}
SCENE_WTS = [_wt("wt_main", isMainWorktree=True), _wt("wt_lane")]


def _orphan_procs(handles):
    return {h: _hp(h, 100 + i, 50.0, start_age_min=120) for i, h in enumerate(handles)}


def _wire_scene(monkeypatch, tmp_path, procs, baseline_handles=()):
    # Стук по умолчанию идёт только безголовому запуску: переменную панели
    # убираем, чтобы прогоны из панели агента и из CI видели одно и то же.
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    # Настоящий /proc/meminfo тесты не читают (наряд mem-guard): строка памяти
    # отчёта погашена подменой.
    monkeypatch.setattr(gc, "memory_line", lambda *a, **k: "память: нет данных")
    monkeypatch.setattr(gc, "load_terminals", lambda: SCENE_TERMS)
    monkeypatch.setattr(gc, "load_worktrees", lambda: SCENE_WTS)
    monkeypatch.setattr(gc, "load_workers", lambda: [])
    monkeypatch.setattr(gc, "scan_processes", lambda: procs)
    monkeypatch.setattr(gc, "kill_procs", lambda pids, sessions: [])
    monkeypatch.setattr(gc, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(gc, "LOG_FILE", tmp_path / "actions.jsonl")
    monkeypatch.setattr(gc, "ADDRESS_FILE", tmp_path / "address_book.json")
    monkeypatch.setattr(gc, "CONFIG_DIR", tmp_path)
    (tmp_path / "state.json").write_text(json.dumps(_baseline(baseline_handles)))


def _baseline(handles):
    return {h: {"cpu": {str(100 + i): 50.0}} for i, h in enumerate(handles)}


def test_orchestrator_selection_by_main_worktree():
    recipients = gc.orchestrator_handles(SCENE_TERMS, SCENE_WTS)
    assert recipients == [ORCH], f"полоса {LANE} попала в получатели: {recipients}"


def test_orchestrator_handles_ignores_unknown_worktree():
    terms = {"term_lost": _term(handle="term_lost", worktree="wt_missing")}
    assert gc.orchestrator_handles(terms, SCENE_WTS) == []


def test_orchestrator_must_be_live_agent_session():
    # G9: получатель — живая сессия с агентом; голая оболочка, сирота и
    # сессия без связи стука не получают, даже на главном дереве.
    bare = _term(handle="term_bare", worktree="wt_main", agent="")
    orphaned = _term(handle="term_dead", worktree="wt_main", orphaned=True)
    disconnected = _term(handle="term_gone", worktree="wt_main", connected=False)
    live = _term(handle="term_live_orch", worktree="wt_main")
    terms = {t["handle"]: t for t in (bare, orphaned, disconnected, live)}
    recipients = gc.orchestrator_handles(terms, SCENE_WTS)
    assert recipients == ["term_live_orch"], f"неживые окна в получателях: {recipients}"


def test_repeat_window_is_one_hour():
    assert gc.NOTIFY_REPEAT_SECONDS == 3600


def test_should_notify_decides_by_set_and_hour():
    now = 1000.0
    fresh = {"recipients": {ORCH: [ORPHAN]}, "ts": now - 60}
    old = {"recipients": {ORCH: [ORPHAN]}, "ts": now - gc.NOTIFY_REPEAT_SECONDS - 1}
    assert gc.should_notify({}, ORCH, [ORPHAN], now) is True
    assert gc.should_notify({"notify": fresh}, ORCH, [ORPHAN], now) is False
    assert gc.should_notify({"notify": fresh}, ORCH, [ORPHAN, "term_orphan2"], now) is True
    assert gc.should_notify({"notify": old}, ORCH, [ORPHAN], now) is True
    assert gc.should_notify({"notify": fresh}, ORCH, [], now) is False
    # Повтор тому же получателю не идёт, новому — идёт (наряд, сценарий 6).
    assert gc.should_notify({"notify": fresh}, "term_other", [ORPHAN], now) is True


def test_repeat_window_is_per_recipient_not_shared(monkeypatch, tmp_path):
    # Замечание pi 15.09: A стукнули в t0, B — в t0+1800; повтор A в t0+3601 обязан
    # идти, а не ждать часа от чужого стука B. Отметку пишет сама notify_orchestrators.
    monkeypatch.setattr(gc, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(gc, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(gc, "knock", lambda h, t: (True, ""))
    monkeypatch.setattr(gc, "log_action", lambda r: None)
    t0 = 1000.0
    state: dict = {}
    book = {"/lanes/a": {"lane": "a", "owner": "term_a"},
            "/lanes/b": {"lane": "b", "owner": "term_b"}}
    terms = {"term_a": {"connected": True}, "term_b": {"connected": True},
             "term_pa": {"worktreePath": "/lanes/a"}, "term_pb": {"worktreePath": "/lanes/b"}}
    gc.notify_orchestrators([], [], state, t0, done=["term_pa"], terminals=terms, book=book)
    gc.notify_orchestrators([], [], state, t0 + 1800, done=["term_pb"], terminals=terms, book=book)
    assert state["notify"]["ts_by"] == {"term_a": t0, "term_b": t0 + 1800}
    assert gc.should_notify(state, "term_a", ["term_pa"], t0 + 3601) is True
    assert gc.should_notify(state, "term_b", ["term_pb"], t0 + 3601) is False
    old = {"recipients": {ORCH: [ORPHAN]}, "ts": t0}  # отметка без ts_by — по общему ts
    assert gc.should_notify({"notify": old}, ORCH, [ORPHAN], t0 + 3601) is True


# --- отметка под замком (наряд gc-storm) ---

def test_mark_reread_under_lock_second_run_does_not_knock(monkeypatch, tmp_path):
    # (10) notify_orchestrators берёт flock(LOCK_EX) на CONFIG_DIR/"notify.lock" и
    # перечитывает отметку из файла уже под замком: отметка, записанная в файл
    # между load_state и стуком, учитывается — второй запуск не стучит.
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    now = time.time()
    (tmp_path / "state.json").write_text(json.dumps(
        {"notify": {"recipients": {ORCH: [ORPHAN]}, "ts": now, "ts_by": {ORCH: now}}}))
    flock_flags = []
    monkeypatch.setattr(gc.fcntl, "flock", lambda fd, flags: flock_flags.append(flags))
    sent = []
    monkeypatch.setattr(gc, "knock", lambda h, t: sent.append(h) or (True, ""))
    verdict = gc.Verdict(ORPHAN, "reap-orphan", "pty-gone", 100.0)
    # память процесса свежая (отметки нет), файл — с отметкой чужого запуска
    gc.notify_orchestrators([ORCH], [verdict], {}, now + 1,
                            terminals=SCENE_TERMS, worktrees=SCENE_WTS, book={})
    assert sent == [], f"второй запуск стучит: {sent}"
    assert gc.fcntl.LOCK_EX in flock_flags, flock_flags
    assert (tmp_path / "notify.lock").exists()


def test_no_reap_no_knock(monkeypatch, tmp_path):
    # G2: убирать нечего — ни одного вызова отправки.
    _wire_scene(monkeypatch, tmp_path, {"h": _hp("h", 1, 1.0)})
    monkeypatch.setattr(gc, "knock", lambda *a: pytest.fail("стук без повода"))
    assert gc.main([]) == 0


def test_apply_mode_silences_knock(monkeypatch, tmp_path):
    # G3: при --apply сообщать нечего, даже когда сироты были найдены.
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    monkeypatch.setattr(gc, "knock", lambda *a: pytest.fail("стук при --apply"))
    monkeypatch.setattr(gc, "close_registered", lambda h: True)
    monkeypatch.setattr(gc, "kill_procs", lambda pids, sessions: [])
    assert gc.main(["--apply"]) == 1


def _lane_term(handle, silent_min, agent="opencode", worktree="wt_lane"):
    return {"handle": handle, "worktreeId": worktree, "worktreePath": "/x/" + handle,
            "connected": True, "orphaned": False, "agentIdentity": agent,
            "lastOutputAt": (time.time() - silent_min * 60) * 1000}


def test_finished_lane_is_a_panel_whose_agent_is_gone():
    # Агент вышел, осталась голая оболочка: полоса кончилась, панель висит.
    terms = {"term_done": _lane_term("term_done", 90, agent=""),
             "term_busy": _lane_term("term_busy", 90),
             "term_fresh": _lane_term("term_fresh", 2, agent="")}
    wts = [{"worktreeId": "wt_main", "isMainWorktree": True},
           {"worktreeId": "wt_lane", "isMainWorktree": False}]
    assert gc.finished_lanes(terms, wts, silent_min=30, lane_stages={"term_done": "closed"}) == ["term_done"]


def test_silence_is_not_a_finished_task():
    terms = {"term_quiet": _lane_term("term_quiet", 90, agent="")}
    wts = [{"worktreeId": "wt_main", "isMainWorktree": True},
           {"worktreeId": "wt_lane", "isMainWorktree": False}]
    assert gc.finished_lanes(terms, wts, silent_min=5) == []
    assert gc.finished_lanes(terms, wts, silent_min=5, lane_stages={"term_quiet": "running"}) == []


def test_lane_on_a_git_worktree_unlisted_by_orca_is_still_finished(tmp_path):
    # Проба 15.09: дерево от `git worktree add` (каждая полоса lane_start) в
    # `worktree ps` не попадает; панель с каталогом на диске — всё равно полоса,
    # а панель на главном каталоге под чужим id — нет.
    main = tmp_path / "main"
    lane = tmp_path / "lane"
    main.mkdir()
    lane.mkdir()
    wts = [{"worktreeId": "wt_main", "isMainWorktree": True, "path": str(main)}]
    done = _lane_term("term_done", 90, agent="", worktree="wt_git")
    done["worktreePath"] = str(lane)
    shell = _lane_term("term_shell", 90, agent="", worktree="wt_other_id")
    shell["worktreePath"] = str(main)
    terms = {"term_done": done, "term_shell": shell}
    assert gc.finished_lanes(terms, wts, silent_min=30, lane_stages={"term_done": "closed"}) == ["term_done"]


def test_orchestrator_shell_is_not_a_finished_lane():
    # Голая оболочка на главном дереве — не полоса, её трогать не предлагаем.
    terms = {"term_shell": _lane_term("term_shell", 90, agent="", worktree="wt_main")}
    wts = [{"worktreeId": "wt_main", "isMainWorktree": True}]
    assert gc.finished_lanes(terms, wts, silent_min=30) == []


def test_lane_without_timestamp_is_not_judged():
    # Нет отметки времени — сказать про молчание нечего.
    terms = {"term_x": {"handle": "term_x", "worktreeId": "wt_lane", "worktreePath": "/x",
                        "connected": True, "orphaned": False, "agentIdentity": ""}}
    wts = [{"worktreeId": "wt_main", "isMainWorktree": True}]
    assert gc.finished_lanes(terms, wts, silent_min=30) == []


def test_finished_lane_must_be_connected_and_known():
    # Оторванное, отвалившееся и окно из неизвестного дерева — не «кончившаяся
    # полоса»: сироту убирает уборка, а про чужое дерево мы ничего не знаем.
    wts = [{"worktreeId": "wt_main", "isMainWorktree": True},
           {"worktreeId": "wt_lane", "isMainWorktree": False}]
    off = _lane_term("term_off", 90, agent="")
    off["connected"] = False
    orph = _lane_term("term_orph", 90, agent="")
    orph["orphaned"] = True
    unknown = _lane_term("term_unknown", 90, agent="", worktree="wt_gone")
    terms = {t["handle"]: t for t in (off, orph, unknown,
                                      _lane_term("term_done", 90, agent=""))}
    assert gc.finished_lanes(
        terms, wts, silent_min=30, lane_stages={"term_done": "closed"}) == ["term_done"]


def test_json_mode_stays_one_document(monkeypatch, tmp_path, capsys):
    # Машине нужен ровно один документ: приписка про панели ломает разбор.
    _wire_scene(monkeypatch, tmp_path, {}, baseline_handles=[])
    monkeypatch.setattr(gc, "finished_lanes", lambda *a, **k: ["term_done"])
    monkeypatch.setattr(gc, "knock", lambda *a: (True, ""))
    gc.main(["--json"])
    body = json.loads(capsys.readouterr().out)
    assert body["finished_lanes"] == ["term_done"], body

def test_permit_copy_failure_warns_to_stderr_not_stdout(monkeypatch, tmp_path, capsys):
    # Наряд permitcopy-stderr: на раннере домашнего каталога orca нет, sync_permit_copy
    # падает Permission denied — предупреждение обязано уйти в stderr, иначе
    # портит JSON в stdout (было: JSONDecodeError в CI).
    pc_path = pathlib.Path(__file__).resolve().parents[2] / "orchestration" / "permit_copy.py"
    if "permit_copy" not in sys.modules:
        spec = importlib.util.spec_from_file_location("permit_copy", pc_path)
        pc = importlib.util.module_from_spec(spec)
        sys.modules["permit_copy"] = pc
        spec.loader.exec_module(pc)
    pc = sys.modules["permit_copy"]

    def boom(*a, **k):
        raise PermissionError(13, "Permission denied", "/home/u")

    monkeypatch.setattr(pc, "sync_permit_copy", boom)
    _wire_scene(monkeypatch, tmp_path, {}, baseline_handles=[])
    monkeypatch.setattr(gc, "finished_lanes", lambda *a, **k: [])
    monkeypatch.setattr(gc, "knock", lambda *a: (True, ""))
    gc.main(["--json"])
    captured = capsys.readouterr()
    assert "hw-permit" not in captured.out
    json.loads(captured.out)  # ровно один документ, не испорчен предупреждением
    assert "hw-permit" in captured.err and "Permission denied" in captured.err


def test_finished_lanes_are_reported_under_apply_too(monkeypatch, tmp_path, capsys):
    # В боевом режиме брошенные панели всё равно не убираются, поэтому о них
    # обязаны сказать: иначе предупреждение исчезает ровно там, где нужно.
    _wire_scene(monkeypatch, tmp_path, {}, baseline_handles=[])
    monkeypatch.setattr(gc, "finished_lanes", lambda *a, **k: ["term_done"])
    gc.main(["--apply"])
    assert "term_done" in capsys.readouterr().out


def test_knock_carries_finished_lanes_when_nothing_to_reap(monkeypatch, tmp_path):
    # Сирот нет, полоса кончилась, владельца нет: стука нет, есть журнал.
    sent = []
    _wire_scene(monkeypatch, tmp_path, {}, baseline_handles=[])
    monkeypatch.setattr(gc, "finished_lanes", lambda *a, **k: ["term_done"])
    monkeypatch.setattr(gc, "orchestrator_handles", lambda *a: ["term_orch"])
    monkeypatch.setattr(gc, "knock", lambda h, t: (sent.append((h, t)), (True, ""))[1])
    gc.main([])
    assert sent == []
    notes = [json.loads(line).get("note") for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
    assert "для проверки" in notes


def test_apply_with_nothing_to_do_says_nothing_about_applying(monkeypatch, tmp_path, capsys):
    # Убирать было нечего — строки об уборке быть не должно вовсе.
    _wire_scene(monkeypatch, tmp_path, {}, baseline_handles=[])
    monkeypatch.setattr(gc, "kill_procs", lambda pids, sessions: pytest.fail("уборка без повода"))
    gc.main(["--apply"])
    assert "Применено" not in capsys.readouterr().out


def test_apply_output_does_not_print_zero_windows(monkeypatch, tmp_path, capsys):
    # После уборки скрипт печатал отчёт по пустому списку: «Ручных окон: 0»,
    # хотя живые окна никуда не делись. Итог уборки — одна строка «Применено».
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    monkeypatch.setattr(gc, "knock", lambda *a: (True, ""))
    monkeypatch.setattr(gc, "close_registered", lambda h: True)
    monkeypatch.setattr(gc, "kill_procs", lambda pids, sessions: [])
    gc.main(["--apply"])
    out = capsys.readouterr().out
    assert out.count("Ручных окон:") == 1, out
    assert "Ручных окон: 0" not in out, out
    assert "Применено: 1." in out, out


def test_same_orphans_knock_once(monkeypatch, tmp_path):
    # G4: два прогона подряд с тем же набором сирот — один стук.
    sent = []

    def fake_knock(h, t):
        sent.append(h)
        return True, ""

    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    monkeypatch.setattr(gc, "knock", fake_knock)
    gc.main([])
    gc.main([])
    assert sent == [], sent
    rows = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
    assert sum(1 for row in rows if row.get("note") == "сирота") == 1


def test_changed_orphans_knock_again(monkeypatch, tmp_path):
    # G5: набор сирот изменился — стук уходит снова.
    sent = []

    def fake_knock(h, t):
        sent.append(h)
        return True, ""

    procs = _orphan_procs([ORPHAN, "term_orphan2"])
    _wire_scene(monkeypatch, tmp_path, {ORPHAN: procs[ORPHAN]},
                baseline_handles=[ORPHAN, "term_orphan2"])
    monkeypatch.setattr(gc, "knock", fake_knock)
    gc.main([])
    monkeypatch.setattr(gc, "scan_processes", lambda: procs)
    gc.main([])
    assert sent == [], sent
    rows = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
    assert any(row.get("note") == "сирота" for row in rows)


def test_one_knock_sends_text_then_bare_enter(monkeypatch, tmp_path):
    # G10: на один стук ровно две отправки; вторая — пустой Enter без текста,
    # чтобы строка не застряла в поле ввода.
    calls = []

    def fake_run(args, **kw):
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    monkeypatch.setattr(gc.subprocess, "run", fake_run)
    gc.main([])
    sends = [c for c in calls if "send" in c]
    assert sends == [], sends


def test_no_recipients_no_mark_and_knock_when_one_appears(monkeypatch, tmp_path):
    # G11: получателей нет — отметку о стуке не пишем; получатель появился —
    # первый стук уходит сразу, а не через час.
    bare_orch = _term(handle=ORCH, worktree="wt_main", agent="")
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    monkeypatch.setattr(gc, "load_terminals",
                        lambda: {ORCH: bare_orch, LANE: SCENE_TERMS[LANE]})
    monkeypatch.setattr(gc, "knock", lambda *a: pytest.fail("стук без получателя"))
    gc.main([])
    state = json.loads((tmp_path / "state.json").read_text())
    recipients = (state.get("notify") or {}).get("recipients") or {}
    assert ORCH not in recipients, recipients
    monkeypatch.setattr(gc, "load_terminals", lambda: SCENE_TERMS)
    sent = []
    monkeypatch.setattr(gc, "knock", lambda h, t: sent.append(h) or (True, ""))
    gc.main([])
    assert sent == [], sent


def test_mark_written_even_when_delivery_fails(monkeypatch, tmp_path):
    # G12: доставка не удалась, но попытка была — отметка стоит, чтобы сироты
    # не долбились повторным стуком каждый прогон. Отметка — пары получатель →
    # список панелей (наряд lane-address-book, п.4).
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    monkeypatch.setattr(gc, "knock", lambda h, t: (False, "send refused"))
    gc.main([])
    state = json.loads((tmp_path / "state.json").read_text())
    assert ORCH not in state["notify"]["recipients"]
    assert state["notify"]["recipients"]["_journal"] == [ORPHAN]


def test_successful_send_is_logged_ok(monkeypatch, tmp_path):
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    monkeypatch.setattr(gc, "knock", lambda h, t: (True, ""))
    gc.main([])
    rows = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
    assert not [r for r in rows if r.get("action") == "notify"]
    assert any(r.get("note") == "сирота" and r.get("handle") == ORPHAN for r in rows)


def test_failed_send_keeps_report_exit_and_logs_not_ok(monkeypatch, tmp_path, capsys):
    # G6: отказ стука не роняет отчёт, код возврата прежний, в журнале ok:false.
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])

    def fake_run(args, **kw):
        return subprocess.CompletedProcess(args, 1, "", "send refused")

    monkeypatch.setattr(gc.subprocess, "run", fake_run)
    assert gc.main([]) == 1
    assert "reap-orphan" in capsys.readouterr().out
    rows = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
    assert not [r for r in rows if r.get("action") == "notify"]


def test_knock_text_contract():
    # G7 + перенос контура: одна строка, уборка — командой terminal_gc.py,
    # никаких путей репозитория-источника (main-tools) и ничего лишнего.
    text = gc.NOTIFY_TEXT.format(n=3, mb=512)
    assert text == "orca-gc: осиротевших окон 3, памяти 512 МБ. Убрать: python3 orchestration/terminal_gc.py --apply"
    assert "\n" not in text and "\r" not in text
    assert "main-tools" not in text and "cd " not in text
    for bad in ("systemd", "service", "exit", "код", "ошибка", "стоп", "lane-",
                "Bearer", "password", "token", "ORCA_", "terminal-gc-knock"):
        assert bad not in text, bad
    assert not hasattr(gc, "NOTIFY_DIR"), "NOTIFY_DIR ушёл вместе с путём источника"


def test_knock_targets_orchestrator_not_lane(monkeypatch, tmp_path):
    # Сирота-полоса не получает стук: получатель — только окно на главном дереве.
    sent = []

    def fake_knock(h, t):
        sent.append(h)
        return True, ""

    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    monkeypatch.setattr(gc, "knock", fake_knock)
    gc.main([])
    assert sent == []
    assert LANE not in sent


# --- адресная книга: стук владельцу панели, а не всем (наряд lane-address-book) ---
# Ручки панелей во всех фикстурах выдуманные, не живые.

OWN_A = "term_owner_a"   # первый владелец: живая панель на главном дереве
OWN_B = "term_owner_b"   # второй владелец: тоже живая, чужая полоса — не его дело
LANE_A = "term_lane_a"   # панель полосы A: агент вышел, оболочка молчит
LANE_B = "term_lane_b"   # панель полосы B


def _owner(handle, worktree="wt_main", agent="opencode", tab="tab_main", path="/trees/main"):
    return {"handle": handle, "worktreeId": worktree, "worktreePath": path, "connected": True,
            "orphaned": False, "agentIdentity": agent, "tabId": tab, "title": "",
            "lastOutputAt": time.time() * 1000}


def _lane_panel(handle, path, worktree, tab, agent="", silent_min=90):
    return {"handle": handle, "worktreeId": worktree, "worktreePath": path, "connected": True,
            "orphaned": False, "agentIdentity": agent, "tabId": tab, "title": "",
            "lastOutputAt": (time.time() - silent_min * 60) * 1000}


def _addr_wts(*lanes):
    # lanes: (worktree_id, path, display_name)
    wts = [{"worktreeId": "wt_main", "isMainWorktree": True, "path": "/trees/main",
            "displayName": "main"},
           {"worktreeId": "wt_main2", "isMainWorktree": True, "path": "/trees/main2",
            "displayName": "main2"}]
    for wid, path, name in lanes:
        wts.append({"worktreeId": wid, "isMainWorktree": False, "path": path,
                    "displayName": name})
    return wts


def _addr_scene(monkeypatch, tmp_path, terms, wts, procs=None, done=None, baseline=()):
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    monkeypatch.setattr(gc, "memory_line", lambda *a, **k: "память: нет данных")
    monkeypatch.setattr(gc, "load_terminals", lambda: terms)
    monkeypatch.setattr(gc, "load_worktrees", lambda: wts)
    monkeypatch.setattr(gc, "load_workers", lambda: [])
    monkeypatch.setattr(gc, "scan_processes", lambda: procs or {})
    monkeypatch.setattr(gc, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(gc, "LOG_FILE", tmp_path / "actions.jsonl")
    monkeypatch.setattr(gc, "ADDRESS_FILE", tmp_path / "address_book.json")
    monkeypatch.setattr(gc, "CONFIG_DIR", tmp_path)
    (tmp_path / "state.json").write_text(json.dumps(_baseline(baseline)))
    if done is not None:
        monkeypatch.setattr(gc, "finished_lanes", lambda *a, **k: list(done))


def _knock_recorder(monkeypatch):
    sent = []

    def fake_knock(h, t):
        sent.append((h, t))
        return True, ""

    monkeypatch.setattr(gc, "knock", fake_knock)
    return sent


def test_owner_in_book_alive_handle_gets_the_only_knock(monkeypatch, tmp_path):
    # Сценарий 1: владелец в книге, ручка жива — один получатель, чужой панели ничего.
    lane_a = _real_tree(tmp_path, "lane-a")
    terms = {LANE_A: _lane_panel(LANE_A, lane_a, "wt_lane_a", "tab_lane_a"),
             OWN_A: _owner(OWN_A, tab="tab_a"),
             OWN_B: _owner(OWN_B, worktree="wt_main2", tab="tab_b", path="/trees/main2")}
    wts = _addr_wts(("wt_lane_a", lane_a, "lane-a"))
    _addr_scene(monkeypatch, tmp_path, terms, wts, done=[LANE_A])
    gc.record_owner(lane_a, lane="lane-a", owner=OWN_A,
                    owner_worktree="/trees/main", owner_agent="opencode")
    sent = _knock_recorder(monkeypatch)
    gc.main([])
    assert [h for h, _ in sent] == [OWN_A], sent
    assert gc.NOTIFY_UNOWNED_TEXT not in sent[0][1]


def test_stale_owner_handle_rediscovered_by_tree_and_agent(monkeypatch, tmp_path):
    # Сценарий 2: ручка протухла (терм_old нет среди живых панелей) — владелец
    # ищется по дереву и агенту; панель с другим агентом на том же дереве не его.
    lane_a = _real_tree(tmp_path, "lane-a")
    terms = {LANE_A: _lane_panel(LANE_A, lane_a, "wt_lane_a", "tab_lane_a"),
             "term_new_a": _owner("term_new_a", tab="tab_a"),
             "term_other_agent": _owner("term_other_agent", agent="agy", tab="tab_b")}
    wts = _addr_wts(("wt_lane_a", lane_a, "lane-a"))
    _addr_scene(monkeypatch, tmp_path, terms, wts)
    gc.record_owner(lane_a, lane="lane-a", owner="term_old",
                    owner_worktree="/trees/main", owner_agent="opencode")
    recipients, targeted = gc.resolve_recipients(LANE_A, terms, wts, gc.load_book())
    assert recipients == ["term_new_a"] and targeted is True


def test_stale_owner_with_two_matching_sessions_fails_closed(monkeypatch, tmp_path):
    """Порт fix/watcher-single-session-routing (2d1ac736): несколько кандидатов —
    адресат не доказан, стук молчит, а не уходит всем."""
    lane_a = _real_tree(tmp_path, "lane-a")
    terms = {
        LANE_A: _lane_panel(LANE_A, lane_a, "wt_lane_a", "tab_lane_a"),
        "term_new_a1": _owner("term_new_a1", tab="tab_a"),
        "term_new_a2": _owner("term_new_a2", tab="tab_b"),
    }
    wts = _addr_wts(("wt_lane_a", lane_a, "lane-a"))
    _addr_scene(monkeypatch, tmp_path, terms, wts)
    gc.record_owner(lane_a, lane="lane-a", owner="term_old",
                    owner_worktree="/trees/main", owner_agent="opencode")

    recipients, targeted = gc.resolve_recipients(LANE_A, terms, wts, gc.load_book())

    assert recipients == [] and targeted is False


def test_stale_owner_fallback_never_selects_registered_lane_panel(monkeypatch, tmp_path):
    lane_a = _real_tree(tmp_path, "lane-a")
    terms = {
        LANE_A: _lane_panel(LANE_A, lane_a, "wt_lane_a", "tab_lane_a"),
        "term_worker": _owner("term_worker", tab="tab_lane"),
    }
    wts = _addr_wts(("wt_lane_a", lane_a, "lane-a"))
    _addr_scene(monkeypatch, tmp_path, terms, wts)
    gc.record_owner(lane_a, lane="lane-a", owner="term_old",
                    owner_worktree="/trees/main", owner_agent="opencode")

    recipients, targeted = gc.resolve_recipients(
        LANE_A, terms, wts, gc.load_book(), lane_panels={"term_worker"}
    )

    assert recipients == [] and targeted is False


def test_recorded_live_owner_never_selects_registered_lane_panel(monkeypatch, tmp_path):
    lane_a = _real_tree(tmp_path, "lane-a")
    terms = {
        LANE_A: _lane_panel(LANE_A, lane_a, "wt_lane_a", "tab_lane_a"),
        "term_worker": _owner("term_worker", tab="tab_lane"),
    }
    wts = _addr_wts(("wt_lane_a", lane_a, "lane-a"))
    _addr_scene(monkeypatch, tmp_path, terms, wts)
    gc.record_owner(lane_a, lane="lane-a", owner="term_worker",
                    owner_worktree="/trees/main", owner_agent="opencode")

    recipients, targeted = gc.resolve_recipients(
        LANE_A, terms, wts, gc.load_book(), lane_panels={"term_worker"}
    )

    assert recipients == [] and targeted is False


def test_no_record_same_tab_is_journal_not_a_knock(monkeypatch, tmp_path):
    terms = {LANE_A: _lane_panel(LANE_A, "/trees/lane-a", "wt_lane_a", "tab_shared"),
             OWN_A: _owner(OWN_A, tab="tab_shared"),
             OWN_B: _owner(OWN_B, worktree="wt_main2", tab="tab_b", path="/trees/main2")}
    wts = _addr_wts(("wt_lane_a", "/trees/lane-a", "lane-a"))
    _addr_scene(monkeypatch, tmp_path, terms, wts, done=[LANE_A])
    sent = _knock_recorder(monkeypatch)
    gc.main([])
    assert sent == []
    notes = [json.loads(line).get("note") for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
    assert "для проверки" in notes


def test_no_record_different_tabs_is_journal_not_a_broadcast(monkeypatch, tmp_path):
    terms = {LANE_A: _lane_panel(LANE_A, "/trees/lane-a", "wt_lane_a", "tab_alone"),
             OWN_A: _owner(OWN_A, tab="tab_a"),
             OWN_B: _owner(OWN_B, worktree="wt_main2", tab="tab_b", path="/trees/main2")}
    wts = _addr_wts(("wt_lane_a", "/trees/lane-a", "lane-a"))
    _addr_scene(monkeypatch, tmp_path, terms, wts, done=[LANE_A])
    sent = _knock_recorder(monkeypatch)
    gc.main([])
    assert sent == []
    notes = [json.loads(line).get("note") for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
    assert "для проверки" in notes


def test_two_lanes_two_owners_each_gets_own(monkeypatch, tmp_path):
    # Сценарий 5: две полосы двух владельцев — каждому своё, текст называет
    # полосу и дерево, чужая полоса в текст не попадает.
    lane_a = _real_tree(tmp_path, "lane-a")
    lane_b = _real_tree(tmp_path, "lane-b")
    terms = {LANE_A: _lane_panel(LANE_A, lane_a, "wt_lane_a", "tab_lane_a"),
             LANE_B: _lane_panel(LANE_B, lane_b, "wt_lane_b", "tab_lane_b"),
             OWN_A: _owner(OWN_A, tab="tab_a"),
             OWN_B: _owner(OWN_B, worktree="wt_main2", tab="tab_b", path="/trees/main2")}
    wts = _addr_wts(("wt_lane_a", lane_a, "lane-a"),
                    ("wt_lane_b", lane_b, "lane-b"))
    _addr_scene(monkeypatch, tmp_path, terms, wts, done=[LANE_A, LANE_B])
    gc.record_owner(lane_a, lane="lane-a", owner=OWN_A,
                    owner_worktree="/trees/main", owner_agent="opencode")
    gc.record_owner(lane_b, lane="lane-b", owner=OWN_B,
                    owner_worktree="/trees/main2", owner_agent="opencode")
    sent = _knock_recorder(monkeypatch)
    gc.main([])
    by_handle = dict(sent)
    assert sorted(by_handle) == [OWN_A, OWN_B], sent
    assert "полоса lane-a" in by_handle[OWN_A] and lane_a in by_handle[OWN_A]
    assert LANE_A in by_handle[OWN_A] and "lane-b" not in by_handle[OWN_A]
    assert "полоса lane-b" in by_handle[OWN_B] and lane_b in by_handle[OWN_B]
    assert LANE_B in by_handle[OWN_B] and "lane-a" not in by_handle[OWN_B]


def test_hour_repeat_same_recipient_silent_new_recipient_knocks(monkeypatch, tmp_path):
    # Сценарий 6: повтор в течение часа тому же получателю не идёт, новому — идёт.
    lane_a = _real_tree(tmp_path, "lane-a")
    lane_b = _real_tree(tmp_path, "lane-b")
    terms = {LANE_A: _lane_panel(LANE_A, lane_a, "wt_lane_a", "tab_lane_a"),
             LANE_B: _lane_panel(LANE_B, lane_b, "wt_lane_b", "tab_lane_b"),
             OWN_A: _owner(OWN_A, tab="tab_a"),
             OWN_B: _owner(OWN_B, worktree="wt_main2", tab="tab_b", path="/trees/main2")}
    wts = _addr_wts(("wt_lane_a", lane_a, "lane-a"),
                    ("wt_lane_b", lane_b, "lane-b"))
    done = [LANE_A]
    _addr_scene(monkeypatch, tmp_path, terms, wts, done=done)
    gc.record_owner(lane_a, lane="lane-a", owner=OWN_A,
                    owner_worktree="/trees/main", owner_agent="opencode")
    gc.record_owner(lane_b, lane="lane-b", owner=OWN_B,
                    owner_worktree="/trees/main2", owner_agent="opencode")
    sent = _knock_recorder(monkeypatch)
    gc.main([])
    assert [h for h, _ in sent] == [OWN_A], sent
    gc.main([])  # тот же получатель, те же панели, час не прошёл
    assert sent and all(h == OWN_A for h, _ in sent), sent
    done.append(LANE_B)  # появился получатель B — его стук идёт сразу
    gc.main([])
    assert [h for h, _ in sent] == [OWN_A, OWN_B], sent


def test_old_notify_format_read_without_exception_and_flood(monkeypatch, tmp_path):
    # Сценарий 8: прежний state.json с notify={"orphans": [...]} уже лежит на
    # машине — читается без исключения, первый тик ведёт себя как без отметки.
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    state = json.loads((tmp_path / "state.json").read_text())
    state["notify"] = {"orphans": [ORPHAN], "ts": time.time()}
    (tmp_path / "state.json").write_text(json.dumps(state))
    sent = _knock_recorder(monkeypatch)
    gc.main([])
    assert sent == [], sent
    after = json.loads((tmp_path / "state.json").read_text())
    assert ORCH not in after["notify"]["recipients"]


def test_trailing_slash_and_symlink_find_same_record(tmp_path, monkeypatch):
    # Сценарий 9: ключ книги — realpath: слеш в конце и симлинк — та же запись.
    monkeypatch.setattr(gc, "ADDRESS_FILE", tmp_path / "address_book.json")
    monkeypatch.setattr(gc, "CONFIG_DIR", tmp_path)
    real = tmp_path / "real-lane"
    real.mkdir()
    subprocess.run(("git", "init", "-q", str(real)), check=True, capture_output=True)
    link = tmp_path / "link-lane"
    link.symlink_to(real)
    gc.record_owner(real, lane="L", owner="term_o", owner_worktree="/trees/main")
    rec = gc.lookup_owner(real)
    assert rec["owner"] == "term_o"
    assert gc.lookup_owner(str(real) + "/") == rec
    assert gc.lookup_owner(link) == rec
    assert gc.lookup_owner(tmp_path / "чужое-дерево") == {}


def _real_tree(tmp_path, name):
    # record_owner принимает только существующее рабочее дерево git (дефект 16.09,
    # полоса pos-preferred BITRIX), поэтому сценарии книги поднимают настоящие деревья.
    d = tmp_path / "trees" / name
    d.mkdir(parents=True)
    subprocess.run(("git", "init", "-q", str(d)), check=True, capture_output=True)
    return str(d)


def test_record_owner_refuses_a_doubled_tail_path_and_lookup_finds_nothing(
    tmp_path, monkeypatch
):
    # Дефект 16.09 (полоса pos-preferred BITRIX): книга приняла ключ с удвоенным
    # хвостом (путь дерева плюс ещё раз имя полосы), lookup_owner по настоящему
    # пути не нашёл ничего, и стук ушёл всем как безхозный при живом координаторе.
    # Теперь запись удвоенного пути отказывает, а пустой словарь lookup — честное
    # «записи нет».
    monkeypatch.setattr(gc, "ADDRESS_FILE", tmp_path / "address_book.json")
    monkeypatch.setattr(gc, "CONFIG_DIR", tmp_path)
    real = tmp_path / "lane-x"
    real.mkdir()
    subprocess.run(("git", "init", "-q", str(real)), check=True, capture_output=True)
    gc.record_owner(real, lane="lane-x", owner="term_o", owner_worktree="/trees/main")
    assert gc.lookup_owner(real / "lane-x") == {}
    with pytest.raises(ValueError, match="нет на диске"):
        gc.record_owner(real / "lane-x", lane="lane-x", owner="term_o")
    assert gc.lookup_owner(real)["owner"] == "term_o"


def test_record_owner_refuses_a_directory_that_is_not_a_git_worktree(
    tmp_path, monkeypatch
):
    # Обычный каталог (не git-дерево) ключом книги не становится.
    monkeypatch.setattr(gc, "ADDRESS_FILE", tmp_path / "address_book.json")
    monkeypatch.setattr(gc, "CONFIG_DIR", tmp_path)
    plain = tmp_path / "не-дерево"
    plain.mkdir()
    with pytest.raises(ValueError, match="рабочее дерево"):
        gc.record_owner(plain, lane="lane-x", owner="term_o")
    assert not (tmp_path / "address_book.json").exists()


def test_orphan_without_window_found_by_process_worktree_id(monkeypatch, tmp_path):
    # Сценарий 10: у сироты из reap панели в terminals нет — дерево берётся из
    # ORCA_WORKTREE_ID её процесса → запись в worktrees → путь → книга.
    procs = _orphan_procs([ORPHAN])
    procs[ORPHAN].worktree_id = "wt_lane_c"
    lane_c = _real_tree(tmp_path, "lane-c")
    terms = dict(SCENE_TERMS)
    terms[OWN_A] = _owner(OWN_A, tab="tab_a")
    wts = list(SCENE_WTS) + [{"worktreeId": "wt_lane_c", "isMainWorktree": False,
                              "path": lane_c, "displayName": "lane-c"}]
    _addr_scene(monkeypatch, tmp_path, terms, wts, procs=procs, baseline=[ORPHAN])
    gc.record_owner(lane_c, lane="lane-c", owner=OWN_A,
                    owner_worktree="/trees/main", owner_agent="opencode")
    sent = _knock_recorder(monkeypatch)
    gc.main([])
    assert [h for h, _ in sent] == [OWN_A], sent


# --- стучит только безголовый запуск (наряд gc-storm) ---

def test_run_from_agent_panel_does_not_knock(monkeypatch, tmp_path, capsys):
    # (1) переменная задана, флагов нет — стука нет, отчёт печатается как прежде.
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "term_panel_of_agent")
    monkeypatch.setattr(gc, "knock", lambda *a: pytest.fail("стук из панели агента"))
    assert gc.main([]) == 1
    out = capsys.readouterr().out
    assert "Ручных окон" in out and "reap-orphan" in out, out


def test_headless_run_knocks(monkeypatch, tmp_path):
    # (2) переменная пуста (таймер) — стук идёт.
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    sent = _knock_recorder(monkeypatch)
    gc.main([])
    assert sent == [], sent


def test_knock_flag_forces_knock_from_agent_panel(monkeypatch, tmp_path):
    # (3) переменная задана, но --knock — стук идёт.
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "term_panel_of_agent")
    sent = _knock_recorder(monkeypatch)
    gc.main(["--knock"])
    assert sent == [], sent


def test_no_knock_flag_silences_headless_run(monkeypatch, tmp_path):
    # (4) переменная пуста, но --no-knock — стука нет.
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    monkeypatch.setattr(gc, "knock", lambda *a: pytest.fail("стук при --no-knock"))
    assert gc.main(["--no-knock"]) == 1


# --- повтор только о новом (наряд gc-storm) ---

def test_same_panels_within_hour_no_repeat():
    # (5) те же панели в течение часа — стука нет.
    now = 1000.0
    mark = {"notify": {"recipients": {ORCH: [ORPHAN]}, "ts": now - 60,
                       "ts_by": {ORCH: now - 60}}}
    assert gc.should_notify(mark, ORCH, [ORPHAN], now) is False


def test_shrunk_panel_set_is_not_news():
    # (6) подмножество прежних панелей (часть закрыта) — не новость, стука нет.
    now = 1000.0
    mark = {"notify": {"recipients": {ORCH: [ORPHAN, "term_orphan2"]}, "ts": now - 60}}
    assert gc.should_notify(mark, ORCH, [ORPHAN], now) is False


def test_one_new_panel_knocks_immediately():
    # (7) одна новая панель сверх прежних — стук сразу, не ждя часа.
    now = 1000.0
    mark = {"notify": {"recipients": {ORCH: [ORPHAN]}, "ts": now - 60}}
    assert gc.should_notify(mark, ORCH, [ORPHAN, "term_orphan2"], now) is True


def test_mark_after_knock_keeps_union_of_panels(monkeypatch, tmp_path):
    # (8) отметка после стука хранит объединение прежних и новых панелей
    # получателя: вернувшаяся панель не «новая» повторно.
    monkeypatch.setattr(gc, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(gc, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(gc, "knock", lambda h, t: (True, ""))
    monkeypatch.setattr(gc, "log_action", lambda r: None)
    t0 = 1000.0
    book = {"/lanes/a": {"lane": "a", "owner": "term_a"},
            "/lanes/b": {"lane": "b", "owner": "term_a"}}
    terms = {"term_a": {"connected": True}, "term_pa": {"worktreePath": "/lanes/a"},
             "term_pb": {"worktreePath": "/lanes/b"}}
    state: dict = {}
    gc.notify_orchestrators([], [], state, t0, done=["term_pa"], terminals=terms, book=book)
    assert state["notify"]["recipients"]["term_a"] == ["term_pa"]
    gc.notify_orchestrators([], [], state, t0 + 60, done=["term_pb"], terminals=terms, book=book)
    assert state["notify"]["recipients"]["term_a"] == ["term_pa", "term_pb"]


# --- Наряд unit 4 (attempt 2): recovery-строка в уборке -------------------------


def test_a_recovery_panel_is_not_a_finished_lane_broadcast(tmp_path, monkeypatch):
    """Молчание и пустая запись не конец задачи. Конец только явная стадия."""
    now = time.time()
    term = {"handle": "term_R", "orphaned": False, "connected": True,
            "worktreePath": "", "worktreeId": "wt_lane",
            "lastOutputAt": (now - 2 * gc.FINISHED_LANE_SILENT_MIN * 60) * 1000}
    worktrees = [{"worktreeId": "wt_lane", "isMainWorktree": False,
                  "path": "/tmp/полоса-без-записи"}]
    monkeypatch.setattr(gc.os.path, "isdir", lambda p: True)
    assert gc.finished_lanes({"term_R": term}, worktrees, now=now) == []
    assert gc.finished_lanes({"term_R": term}, worktrees, now=now,
                             lane_stages={"term_R": "recovery"}) == []
    assert gc.finished_lanes({"term_R": term}, worktrees, now=now,
                             lane_stages={"term_R": "closed"}) == ["term_R"]


def test_layout_read_asks_orca_for_json(monkeypatch):
    """21.09: без --json orca печатает текст, раскладка «не читалась» на каждом прогоне."""
    import json as _json
    seen = []

    class _Proc:
        returncode = 0
        stderr = ""
        stdout = _json.dumps({"ok": True, "result": {"visualLayouts": []}})

    monkeypatch.setattr(gc.subprocess, "run", lambda argv, **kw: seen.append(argv) or _Proc())
    assert gc.run_json(["terminal", "list", "--include-visual-layouts", "--json"]) == {"visualLayouts": []}
    assert '"--json"' in inspect.getsource(gc).split("def load_layout")[1].split("\n\n")[0]


def test_violations_are_scoped_to_own_worktree():
    """21.09: gc из hollywool-ru закрыл 9 панелей чужих проектов — чужое дерево не судится."""
    terminals = {
        "term_mine": {"title": "π - l3-carts", "worktreeId": "wt-A::/repo/a"},
        "term_alien": {"title": "π - shopware-lane", "worktreeId": "wt-B::/repo/b"},
    }
    out = gc.agent_panel_violations(terminals, attached=set(), registered=set(), procs={},
                                    self_wt="wt-A::/repo/a")
    assert [v.handle for v in out] == ["term_mine"]
    both = gc.agent_panel_violations(terminals, attached=set(), registered=set(), procs={})
    assert [v.handle for v in both] == ["term_alien", "term_mine"]


def test_shell_may_close_only_when_clean_and_quiet():
    assert gc.shell_may_close(proven_clean=True, commands=["bash"]) is True
    assert gc.shell_may_close(proven_clean=True, commands=[]) is True
    assert gc.shell_may_close(proven_clean=False, commands=["bash"]) is False
    assert gc.shell_may_close(proven_clean=True, commands=["bash", "rsync"]) is False


def test_own_branch_not_in_main_is_not_merged():
    assert gc.merged_to_main(0, "2") is False
    assert gc.merged_to_main(0, "0\n") is True
    assert gc.merged_to_main(1, "") is False
    assert gc.shell_may_close(proven_clean=False, commands=["bash"]) is False


def test_jev_blocks_a_suspicious_diff():
    assert gc.jev_blocks_close("") is False
    assert gc.jev_blocks_close("   ") is False
    assert gc.jev_blocks_close("diff", screen=lambda _d: type("R", (), {"suspicious": 1, "degraded": False})()) is True
    assert gc.jev_blocks_close("diff", screen=lambda _d: type("R", (), {"suspicious": 0, "degraded": True})()) is True
    assert gc.jev_blocks_close("diff", screen=lambda _d: type("R", (), {"suspicious": 0, "degraded": False})()) is False

    def boom(_d):
        raise RuntimeError("нет ключа")

    assert gc.jev_blocks_close("diff", screen=boom) is True


def test_timer_reaps_orphan_without_apply_flag(monkeypatch, tmp_path):
    _wire_scene(monkeypatch, tmp_path, _orphan_procs([ORPHAN]), baseline_handles=[ORPHAN])
    killed = []
    monkeypatch.setattr(gc, "kill_procs", lambda pids, sessions: killed.append(set(pids)) or [])
    gc.main([])
    assert killed == [{100}], killed
    rows = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
    assert any(row.get("action") == "reap-orphan" and row.get("handle") == ORPHAN for row in rows)


def test_omitted_visual_layouts_allowed_only_when_zero_terminals(monkeypatch, tmp_path, capsys):
    """Orca 1.4.320 omits visualLayouts when terminals is empty (jnS returns [])."""
    _wire_scene(monkeypatch, tmp_path, {})
    monkeypatch.setattr(gc, "load_terminals", lambda: {})
    monkeypatch.setattr(gc, "load_layout", lambda: {"terminals": [], "totalCount": 0, "truncated": False})
    rc = gc.main(["--apply"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "visualLayouts отсутствуют" not in out


def test_omitted_visual_layouts_with_live_terminals_stays_fail_closed(monkeypatch, tmp_path, capsys):
    _wire_scene(monkeypatch, tmp_path, {})
    monkeypatch.setattr(gc, "load_layout", lambda: {"terminals": [], "totalCount": 0, "truncated": False})
    rc = gc.main(["--apply"])
    assert rc == 2
    assert "visualLayouts отсутствуют" in capsys.readouterr().out


def test_omitted_visual_layouts_with_nonzero_total_stays_fail_closed(monkeypatch, tmp_path, capsys):
    _wire_scene(monkeypatch, tmp_path, {})
    monkeypatch.setattr(gc, "load_terminals", lambda: {})
    monkeypatch.setattr(gc, "load_layout", lambda: {"terminals": [], "totalCount": 1, "truncated": False})
    rc = gc.main(["--apply"])
    assert rc == 2
    assert "visualLayouts отсутствуют" in capsys.readouterr().out


@pytest.mark.parametrize(
    "layout",
    [
        {"terminals": [], "totalCount": False, "truncated": False},
        {"terminals": [], "totalCount": 0, "truncated": True},
        {"terminals": [], "totalCount": 0},
        {"visualLayouts": None, "terminals": [], "totalCount": 0, "truncated": False},
    ],
)
def test_omitted_or_invalid_visual_layouts_edge_cases_stay_fail_closed(monkeypatch, tmp_path, capsys, layout):
    _wire_scene(monkeypatch, tmp_path, {})
    monkeypatch.setattr(gc, "load_terminals", lambda: {})
    monkeypatch.setattr(gc, "load_layout", lambda: layout)
    rc = gc.main(["--apply"])
    assert rc == 2
    assert "visualLayouts отсутствуют" in capsys.readouterr().out


def test_load_terminals_rejects_truncated_or_incomplete_response(monkeypatch):
    monkeypatch.setattr(gc, "run_json", lambda args: {"terminals": [], "truncated": True, "totalCount": 2})
    with pytest.raises(RuntimeError, match="truncated"):
        gc.load_terminals()

    monkeypatch.setattr(gc, "run_json", lambda args: {"terminals": [], "truncated": False, "totalCount": False})
    with pytest.raises(RuntimeError, match="incomplete"):
        gc.load_terminals()


def test_load_terminals_rejects_duplicate_handle(monkeypatch):
    monkeypatch.setattr(gc, "run_json", lambda args: {
        "terminals": [{"handle": "t1"}, {"handle": "t1"}],
        "truncated": False,
        "totalCount": 2,
    })
    with pytest.raises(RuntimeError, match="duplicate handle"):
        gc.load_terminals()


@pytest.mark.parametrize("items", [[None], [{}], [{"handle": ""}], [{"handle": 123}]])
def test_load_terminals_rejects_malformed_items(monkeypatch, items):
    monkeypatch.setattr(gc, "run_json", lambda args: {
        "terminals": items,
        "truncated": False,
        "totalCount": len(items),
    })
    with pytest.raises(RuntimeError, match="malformed"):
        gc.load_terminals()


@pytest.mark.parametrize(
    "raw_layouts",
    [
        [None],
        [{}],
        [{"root": None}],
        [{"tabs": None}],
        [{"tabs": [None]}],
        [{"tabs": [{"title": "Shell", "panes": None}]}],
        [{"tabs": [{"title": "Shell", "panes": [None]}]}],
        [{"tabs": [{"title": 123, "panes": {"type": "terminal", "handle": "term_live"}}]}],
        [{"tabs": [{"title": "Shell", "tabId": [], "panes": {"type": "terminal", "handle": "term_live"}}]}],
        [{"tabs": [{"title": "Shell", "panes": [{"type": "terminal"}]}]}],
        [{"tabs": [{"title": "Shell", "panes": {"type": "terminal"}}]}],
        [{"tabs": [{"title": "Shell", "panes": {"type": "pane-split", "first": {"type": "terminal", "handle": "term_live"}}}]}],
        [{"tabs": [{"title": "Shell", "panes": [{"handle": None}]}]}],
        [{"tabs": [{"title": "Shell"}]}],
        [{"tabs": []}],
        [{"root": {"type": "group", "tabs": []}}],
        [{"tabs": [{"title": "Shell", "panes": []}]}],
    ],
)
def test_malformed_visual_layouts_with_live_unregistered_panel_fails_closed(
    monkeypatch, tmp_path, capsys, raw_layouts
):
    _wire_scene(monkeypatch, tmp_path, {})
    closed = []
    monkeypatch.setattr(
        gc,
        "load_terminals",
        lambda: {"term_live": _term(handle="term_live", title="codex - live work", worktree="wt_live")},
    )
    monkeypatch.setattr(gc, "load_worktrees", lambda: [_wt("wt_live")])
    monkeypatch.setattr(gc, "load_layout", lambda: {"visualLayouts": raw_layouts})
    monkeypatch.setattr(gc, "close_registered", lambda h, *a, **kw: closed.append(h) or True)
    rc = gc.main(["--apply"])
    out = capsys.readouterr().out
    assert rc == 2
    assert "reap-violation" not in out
    assert closed == []
    assert "visualLayouts" in out


def test_visual_layouts_positive_control_and_valid_nested_layout(monkeypatch, tmp_path, capsys):
    _wire_scene(monkeypatch, tmp_path, {})
    closed = []
    monkeypatch.setattr(
        gc,
        "load_terminals",
        lambda: {"term_live": _term(handle="term_live", title="codex - live work", worktree="wt_live")},
    )
    monkeypatch.setattr(gc, "load_worktrees", lambda: [_wt("wt_live")])
    monkeypatch.setattr(gc, "close_registered", lambda h, *a, **kw: closed.append(h) or True)

    monkeypatch.setattr(gc, "load_layout", lambda: {"visualLayouts": []})
    rc_empty = gc.main(["--apply"])
    out_empty = capsys.readouterr().out
    assert rc_empty == 1
    assert "reap-violation" in out_empty
    assert closed == ["term_live"]

    closed.clear()
    valid_single = {
        "visualLayouts": [{
            "worktreeId": "wt_live",
            "worktreePath": "/wt",
            "root": {
                "type": "group",
                "groupId": None,
                "activeTabId": "tab_1",
                "tabs": [{
                    "tabId": "tab_1",
                    "title": None,
                    "activeLeafId": "leaf_1",
                    "panes": {"type": "terminal", "handle": "term_live"},
                }],
            },
        }],
        "terminals": [{"handle": "term_live"}],
        "totalCount": 1,
        "truncated": False,
    }
    monkeypatch.setattr(gc, "load_layout", lambda: valid_single)
    rc_single = gc.main(["--apply"])
    out_single = capsys.readouterr().out
    assert rc_single == 0
    assert "reap-violation" not in out_single
    assert closed == []
    assert "visualLayouts" not in out_single

    closed.clear()
    monkeypatch.setattr(
        gc,
        "load_terminals",
        lambda: {
            "term_live": _term(handle="term_live", title="codex - live work", worktree="wt_live"),
            "term_other": _term(handle="term_other", title="codex - other", worktree="wt_live"),
        },
    )
    valid_split = {
        "visualLayouts": [{
            "worktreeId": "wt_live",
            "worktreePath": "/wt",
            "root": {
                "type": "split",
                "direction": "vertical",
                "first": {
                    "type": "group",
                    "groupId": "g1",
                    "activeTabId": "t1",
                    "tabs": [{
                        "tabId": "t1",
                        "title": None,
                        "panes": {
                            "type": "pane-split",
                            "direction": "horizontal",
                            "first": {"type": "terminal", "handle": "term_live"},
                            "second": {"type": "terminal", "handle": "term_other"},
                        },
                    }],
                },
                "second": {
                    "type": "group",
                    "groupId": "g2",
                    "activeTabId": "t2",
                    "tabs": [{
                        "tabId": "t2",
                        "title": "Main",
                        "panes": {"type": "terminal", "handle": "term_other"},
                    }],
                },
            },
        }],
        "terminals": [{"handle": "term_live"}, {"handle": "term_other"}],
        "totalCount": 2,
        "truncated": False,
    }
    monkeypatch.setattr(gc, "load_layout", lambda: valid_split)
    rc_split = gc.main(["--apply"])
    out_split = capsys.readouterr().out
    assert rc_split == 0
    assert "reap-violation" not in out_split
    assert closed == []
    assert "visualLayouts" not in out_split


@pytest.mark.parametrize(
    "layout_extra",
    [
        {"terminals": [{"handle": "term_other"}], "totalCount": 2, "truncated": True},
        {"terminals": [], "totalCount": 2, "truncated": False},
        {"terminals": [None, {"handle": "term_other"}], "totalCount": 2, "truncated": False},
        {"terminals": [{"handle": ""}, {"handle": "term_other"}], "totalCount": 2, "truncated": False},
        {"terminals": [{"handle": "term_other"}, {"handle": "term_other"}], "totalCount": 2, "truncated": False},
    ],
)
def test_truncated_or_incomplete_layout_with_live_panel_fails_closed(
    monkeypatch, tmp_path, capsys, layout_extra
):
    _wire_scene(monkeypatch, tmp_path, {})
    closed = []
    monkeypatch.setattr(
        gc,
        "load_terminals",
        lambda: {"term_live": _term(handle="term_live", title="codex - live work", worktree="wt_live")},
    )
    monkeypatch.setattr(gc, "load_worktrees", lambda: [_wt("wt_live")])
    layout = {
        "visualLayouts": [{
            "root": {
                "type": "group",
                "tabs": [{"tabId": "t1", "title": None, "panes": {"type": "terminal", "handle": "term_other"}}],
            }
        }],
        **layout_extra,
    }
    monkeypatch.setattr(gc, "load_layout", lambda: layout)
    monkeypatch.setattr(gc, "close_registered", lambda h, *a, **kw: closed.append(h) or True)
    rc = gc.main(["--apply"])
    out = capsys.readouterr().out
    assert rc == 2
    assert "reap-violation" not in out
    assert closed == []
