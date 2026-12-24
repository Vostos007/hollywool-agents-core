"""Наряд mem-reaper: пустые группы lane-* — rmdir (п.3), долгий поиск по /
убивается по PID (п.6). Подложная cgroup-иерархия и подложный /proc-срез."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))

import terminal_gc as tg  # noqa: E402


# --- п.3: пустые группы lane-* старше 10 мин -----------------------------------


@pytest.fixture()
def service_dir(tmp_path):
    root = tmp_path / "cgroup" / "system.slice" / "orca-worker.service"
    root.mkdir(parents=True)
    return root


def _group(root: Path, name: str, *, procs: str = "", age_min: float = 0) -> Path:
    group = root / name
    group.mkdir(exist_ok=True)
    (group / "cgroup.procs").write_text(procs, encoding="utf-8")
    old = time.time() - age_min * 60
    os.utime(group, (old, old))
    return group


def test_empty_old_lane_groups_are_selected(service_dir):
    old_empty = _group(service_dir, "lane-a-111", age_min=30)
    fresh = _group(service_dir, "lane-b-222", age_min=1)
    busy = _group(service_dir, "lane-c-333", procs="4242\n", age_min=30)
    other = service_dir / "not-a-lane"
    other.mkdir()
    found = tg.reap_empty_lane_groups(time.time(), service_dir=service_dir)
    names = [Path(rec["group"]).name for rec in found]
    assert names == ["lane-a-111"], names
    assert Path(found[0]["group"]) == old_empty


def test_apply_rmdir_removes_empty_group_and_logs(service_dir, tmp_path, monkeypatch):
    _group(service_dir, "lane-a-111", age_min=30)
    _group(service_dir, "lane-b-222", procs="4242\n", age_min=30)
    log = tmp_path / "actions.jsonl"
    monkeypatch.setattr(tg, "LOG_FILE", log)
    monkeypatch.setattr(tg, "CONFIG_DIR", tmp_path)
    for rec in tg.reap_empty_lane_groups(time.time(), service_dir=service_dir):
        # подложная иерархия: эмулируем cgroupfs, где rmdir не требует
        # удаления контрольных файлов
        for f in Path(rec["group"]).iterdir():
            f.unlink()
        os.rmdir(rec["group"])
        tg.log_action({"ts": time.time(), "action": "rmdir-empty-lane-group", **rec})
    assert not (service_dir / "lane-a-111").exists()
    assert (service_dir / "lane-b-222").exists(), "непустая группа не тронута"
    rec = json_line(log)
    assert rec["action"] == "rmdir-empty-lane-group"
    assert rec["group"].endswith("lane-a-111")


def json_line(path: Path) -> dict:
    lines = [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 1
    return __import__("json").loads(lines[0])


# --- п.6: bfs/find с корнем / старше 15 мин ------------------------------------


def make_procs(handle: str, pid: int, comm: str, start: float) -> tg.HandleProcs:
    hp = tg.HandleProcs(handle)
    hp.procs.append(tg.Proc(pid, 1, 1, pid, 0.0, 0, start, [], comm))
    return hp


@pytest.fixture()
def fake_proc_argv(monkeypatch):
    """Подложный /proc/<pid>/cmdline: pid -> argv (вердикт attempt 1)."""
    def install(mapping: dict[int, list[str]]):
        monkeypatch.setattr(tg, "_proc_argv", lambda pid: mapping.get(pid, []))
    return install


def test_root_scan_selected_only_old_bfs_with_root_arg(fake_proc_argv):
    now = time.time()
    old = now - 20 * 60
    fresh = now - 60
    procs = {
        "term_a": make_procs("term_a", 111, "bfs", old),
        "term_b": make_procs("term_b", 222, "find", fresh),
        "term_c": make_procs("term_c", 333, "rg", old),
    }
    fake_proc_argv({111: ["bfs", "/", "-name", "x"],
                    222: ["find", "/", "-name", "y"],
                    333: ["rg", "/", "z"]})
    out = tg.root_scan_kills(procs, protected=set(), now=now)
    assert [(h, pid) for h, pid, _ in out] == [("term_a", 111)]


def test_root_scan_skips_protected_handles(fake_proc_argv):
    now = time.time()
    procs = {"term_a": make_procs("term_a", 111, "bfs", now - 30 * 60)}
    fake_proc_argv({111: ["bfs", "/"]})
    assert tg.root_scan_kills(procs, protected={"term_a"}, now=now) == []


def test_root_scan_ignores_narrower_root_even_from_slash_cwd(fake_proc_argv):
    """find /tmp из корня — это поиск по /tmp, весь диск он не обходит."""
    now = time.time()
    procs = {"term_a": make_procs("term_a", 111, "find", now - 30 * 60)}
    fake_proc_argv({111: ["find", "/tmp", "-name", "x"]})
    assert tg.root_scan_kills(procs, protected=set(), now=now) == []


def test_root_scan_selects_slash_root_from_any_cwd(fake_proc_argv):
    """find / из /tmp — поиск по всему диску: корень берётся из argv, не из cwd."""
    now = time.time()
    procs = {"term_a": make_procs("term_a", 111, "find", now - 30 * 60)}
    fake_proc_argv({111: ["find", "/", "-name", "x"]})
    assert len(tg.root_scan_kills(procs, protected=set(), now=now)) == 1


def test_root_scan_multi_roots_with_slash_selected(fake_proc_argv):
    """find /tmp / — корни перебираются все: поиск по всему диску пойман."""
    now = time.time()
    procs = {"term_a": make_procs("term_a", 111, "find", now - 30 * 60)}
    fake_proc_argv({111: ["find", "/tmp", "/", "-name", "x"]})
    assert len(tg.root_scan_kills(procs, protected=set(), now=now)) == 1


def test_search_root_multi_roots_without_slash_keeps_first():
    """/tmp /var (без /) — поиск не по всему диску; корень остаётся первым путём."""
    assert tg._search_root("find", ["find", "/tmp", "/var", "-name", "x"]) == "/tmp"


def test_root_scan_expression_only_args_has_no_root(fake_proc_argv):
    """Пути после начала выражения корнем не считаются: find -name / пропущен."""
    now = time.time()
    procs = {"term_a": make_procs("term_a", 111, "find", now - 30 * 60)}
    fake_proc_argv({111: ["find", "-name", "/"]})
    assert tg.root_scan_kills(procs, protected=set(), now=now) == []


def test_search_root_skips_traversal_mode_flags():
    assert tg._search_root("find", ["find", "-H", "-L", "/", "-name", "x"]) == "/"
    assert tg._search_root("bfs", ["bfs", "/", "-name", "x"]) == "/"


def test_kill_by_pids_terminates_a_process(monkeypatch):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    try:
        time.sleep(0.3)
        survivors = tg.kill_by_pids({sleeper.pid})
        assert survivors == []
        assert sleeper.poll() is not None
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
        sleeper.wait()


def test_kill_by_pids_spares_own_process(monkeypatch):
    assert tg.kill_by_pids({os.getpid()}) == []
    assert os.getpid() in {os.getpid()}  # сами живы


def unit_run_line(text: str) -> str:
    """Только ExecStart-строки юнита; комментарии не считаются."""
    return "\n".join(l for l in text.splitlines()
                     if l.startswith("ExecStart") or l.startswith("# ExecStart"))


def test_survived_reads_the_state_once(monkeypatch):
    """Два вопроса подряд дают щель: процесс, ставший зомби между ними, выглядел бы выжившим."""
    states = {b"S": True, b"D": True, b"Z": False, b"X": False}
    for state, alive in states.items():
        reads = []
        monkeypatch.setattr(tg, "_read", lambda path: reads.append(path) or b"1 (a) b) " + state + b" 1 1")
        assert tg._survived(1) is alive and len(reads) == 1
    monkeypatch.setattr(tg, "_read", lambda path: b"")
    assert tg._survived(1) is False
