"""Admission uses complete, explicit fake cgroups; never starts real work."""
import importlib.util
import io
from pathlib import Path

import pytest

from orchestration.hw_permit import WORKER_UNIT

WORKER_SERVICE = WORKER_UNIT.rsplit("/", 1)[-1]

MODULE = Path(__file__).resolve().parents[1] / "hw_permit.py"
M = 1024**2
G = 1024**3


def group(path, high="max", maximum="max", current=0):
    path.mkdir(parents=True, exist_ok=True)
    for name, value in (("high", high), ("max", maximum), ("current", current)):
        (path / f"memory.{name}").write_text(f"{value}\n")
    return path


@pytest.fixture
def hw(tmp_path, monkeypatch):
    root = tmp_path / "cgroup"
    group(root / "system.slice")
    group(root / f"system.slice/{WORKER_SERVICE}", 28*G, 32*G, G)
    proc = tmp_path / "membership"
    proc.write_text(f"0::/system.slice/{WORKER_SERVICE}\n")
    monkeypatch.setenv("HW_PERMIT_CGROUP_ROOT", str(root))
    monkeypatch.setenv("HW_PERMIT_PROC_CGROUP", str(proc))
    monkeypatch.setenv("HW_PERMIT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("HW_PERMIT_MIN_MEM_MB", "3072")
    monkeypatch.setenv("HW_PERMIT_REQUIRE_CPU_PSI", "0")
    monkeypatch.delenv("HW_PERMIT_HELD", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "local")
    spec = importlib.util.spec_from_file_location("memory_capacity", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_meminfo_fields", lambda: {"MemAvailable": 80_000_000})
    monkeypatch.setattr(mod, "_cpu_pressure_psi", lambda: 0.0)
    monkeypatch.setattr(mod, "_load1", lambda: 0.0)  # not the real host: a loaded one denied tests
    monkeypatch.setattr(mod, "_host_mem_full_psi", lambda: 0.0)
    monkeypatch.setattr(mod, "_slot_held_by_ancestor", lambda kind: None)
    return mod


def service(hw):
    return hw.CGROUP_ROOT / f"system.slice/{WORKER_SERVICE}"


def test_memory_burst_diagnosis_reuses_admission_for_worker_only(hw, monkeypatch):
    group(service(hw), 16*G, 18*G, 15*G)
    assert not hw.resources("lane")["mem_ok"]
    assert hw.memory_burst_blocker() == (True, WORKER_SERVICE)
    assert not hw.memory_burst_blocker(17*G)[0]  # 2 GiB is still below the permit threshold
    assert hw.memory_burst_blocker(20*G)[0]

    group(service(hw).parent, 20*G, 22*G, 19*G)
    assert hw.memory_burst_blocker() == (False, "another cgroup also blocks admission")
    group(service(hw).parent)
    monkeypatch.setattr(hw, "_cpu_pressure_psi", lambda: 25.0)
    assert hw.memory_burst_blocker() == (False, "CPU PSI also blocks admission")
    monkeypatch.setattr(hw, "_cpu_pressure_psi", lambda: 0.0)
    monkeypatch.setattr(hw, "_meminfo_fields", lambda: {"MemAvailable": 2000_000})
    assert hw.memory_burst_blocker() == (False, "host memory also blocks admission")
    monkeypatch.setattr(hw, "_meminfo_fields", lambda: {"MemAvailable": 18*G // 1024})
    assert hw.memory_burst_blocker(20*G, new_max=22*G, host_reserve=12*G) == (
        False, "insufficient spare host RAM after reserve")
    monkeypatch.setattr(hw, "_meminfo_fields", lambda: {"MemAvailable": 19*G // 1024})
    group(service(hw).parent, 24*G, 26*G, 16*G)
    assert hw.memory_burst_blocker(20*G, new_max=22*G, host_reserve=12*G) == (
        False, "burst would consume an ancestor's admission headroom")
    group(service(hw).parent)
    assert hw.memory_burst_blocker(20*G, new_max=22*G, host_reserve=12*G)[0]


def test_memory_burst_cli_is_advisory(hw, capsys):
    group(service(hw), 16*G, 18*G, 15*G)
    assert hw.main(["memory-burst"]) == 0
    assert f"candidate ({WORKER_SERVICE})" in capsys.readouterr().out
    assert not hw.SLOT_DIR.exists()


@pytest.mark.parametrize("high,maximum,current,parent,head", [
    (28*G, 32*G, 28*G-35*M, None, 35),
    (28*G, "max", 28*G-35*M, None, 35),
    (28*G, 32*G, 28*G+M, None, 0),
    (32*G, 28*G, 28*G-35*M, None, 35),
    ("max", 32*G, G, (8*G, 16*G, 8*G-64*M), 64),
])
def test_reproduced_current_memory_admission_failures(hw, high, maximum, current, parent, head):
    group(service(hw), high, maximum, current)
    if parent:
        group(service(hw).parent, *parent)
    res = hw.resources()
    assert res["parent_head_mb"] == head
    assert res["mem_ok"] is False


@pytest.mark.parametrize("high,maximum,current,head,ok", [
    ("max", 8*G, G, 7168, True),
    ("max", "max", G, None, True),
    (0, "max", 0, 0, False),
    (8*G, 9*G, 8*G, 0, False),
    (8*G, 9*G, 8*G+M, 0, False),
    (8*G, 9*G, 5*G, 3072, True),
    (8*G, 9*G, 5*G+1, 3071, False),
])
def test_limit_boundaries(hw, high, maximum, current, head, ok):
    group(service(hw), high, maximum, current)
    res = hw.resources()
    assert res["parent_head_mb"] == head
    assert res["mem_ok"] is ok
    assert res["memory_unknown"] is None


@pytest.mark.parametrize("filename", ["memory.high", "memory.max", "memory.current"])
@pytest.mark.parametrize("bad", [None, "garbage", "-1", "", "1.5", "+1", "1_000", "１２"])
def test_incomplete_or_invalid_facts_never_admit(hw, filename, bad):
    path = service(hw) / filename
    path.unlink() if bad is None else path.write_text(bad)
    res = hw.resources()
    assert res["mem_ok"] is False
    assert filename in res["memory_unknown"]


@pytest.mark.parametrize("filename", ["memory.high", "memory.max", "memory.current"])
def test_unreadable_facts_are_unknown(hw, monkeypatch, filename):
    target = service(hw) / filename
    target.chmod(0)  # настоящий отказ в чтении
    try:
        assert hw.resources()["mem_ok"] is False
        assert filename in hw.resources()["memory_unknown"]
    finally:
        target.chmod(0o644)


@pytest.mark.parametrize("body", [None, "", f"1:memory:/system.slice/{WORKER_SERVICE}\n", "0::relative\n", f"0::/../{WORKER_SERVICE}\n", f"0::/system.slice/../{WORKER_SERVICE}\n", f"0::/system.slice//{WORKER_SERVICE}\n", "0::/\n0::/system.slice\n"])
def test_invalid_membership_cannot_be_replaced_by_worker_fallback(hw, body):
    hw.PROC_CGROUP.unlink() if body is None else hw.PROC_CGROUP.write_text(body)
    res = hw.resources()
    assert res["mem_ok"] is False
    assert "membership" in res["memory_unknown"]


def test_symlink_escape_is_unknown(hw, tmp_path):
    outside = group(tmp_path / "outside")
    (hw.CGROUP_ROOT / "escape").symlink_to(outside, target_is_directory=True)
    hw.PROC_CGROUP.write_text("0::/escape\n")
    assert hw.resources()["mem_ok"] is False


def test_inner_lane_and_ancestors_use_their_own_current(hw):
    group(service(hw) / "lane", 4*G, 8*G, 4*G-70*M)
    hw.PROC_CGROUP.write_text(f"0::/system.slice/{WORKER_SERVICE}/lane\n")
    assert hw.resources()["parent_head_mb"] == 70
    group(service(hw).parent, 40*G, 50*G, 40*G-40*M)
    assert hw.resources()["parent_head_mb"] == 40


def test_app_slice_chain_is_not_replaced_by_worker_guard(hw):
    group(hw.CGROUP_ROOT / "app.slice", 6*G, "max", 6*G-30*M)
    group(hw.CGROUP_ROOT / "app.slice/synthetic.scope")
    hw.PROC_CGROUP.write_text("0::/app.slice/synthetic.scope\n")
    assert hw.resources()["parent_head_mb"] == 30
    group(hw.CGROUP_ROOT / "app.slice")
    group(service(hw), 28*G, 32*G, 28*G-20*M)
    assert hw.resources()["parent_head_mb"] == 20


def test_root_namespace_limits_are_not_skipped(hw):
    hw.PROC_CGROUP.write_text("0::/\n")
    group(hw.CGROUP_ROOT, 2*G, 4*G, 2*G-M)
    assert hw.resources()["parent_head_mb"] == 1
    assert hw.resources()["mem_ok"] is False
    assert hw.resources()["memory_unknown"] == "cgroup root may hide ancestors"


@pytest.mark.parametrize("high,maximum,head", [("max", "max", None), (64*G, 80*G, 63*1024)])
def test_visible_root_cannot_prove_hidden_ancestor_capacity(hw, high, maximum, head):
    hw.PROC_CGROUP.write_text("0::/\n")
    group(service(hw))
    group(hw.CGROUP_ROOT, high, maximum, G)
    res = hw.resources()
    assert res["parent_head_mb"] == head
    assert res["mem_ok"] is False
    assert res["memory_unknown"] == "cgroup root may hide ancestors"


def test_real_root_without_limit_files_and_explicit_unlimited_chain(hw, monkeypatch):
    group(service(hw))
    res = hw.resources()
    assert res["parent_head_mb"] is None and res["memory_unknown"] is None
    assert res["mem_ok"] is True
    monkeypatch.setattr(hw, "_meminfo_fields", lambda: {"MemAvailable": 500_000})
    assert hw.resources()["mem_ok"] is False


@pytest.mark.parametrize("kind", ["tests", "lane", "review"])
@pytest.mark.parametrize("take_slot", [False, True])
@pytest.mark.parametrize("priority", ["local", "ci"])
@pytest.mark.parametrize("unknown", [False, True])
def test_memory_defers_every_new_heavy_admission_without_command_effect(hw, monkeypatch, kind, take_slot, priority, unknown):
    group(service(hw), 28*G, 32*G, 28*G-35*M)
    if unknown:
        (service(hw) / "memory.high").unlink()
    monkeypatch.setenv("HW_PERMIT_PRIORITY", priority)
    monkeypatch.setattr(hw.subprocess, "run", lambda *a, **k: pytest.fail("command before admission"))
    assert hw.run_result(kind, ["synthetic"], take_slot=take_slot, timeout_s=0) == (124, True)
    assert not list(hw.SLOT_DIR.glob(f"{kind}-*.json"))
    assert not list(hw.SLOT_DIR.glob(f"{kind}.waiters/*.json"))


def test_unknown_recovers_with_bounded_wait_diagnostic(hw, monkeypatch):
    (service(hw) / "memory.high").unlink()
    monkeypatch.setattr(hw, "ANNOUNCE_SEC", 0)
    stream = io.StringIO()
    calls = []
    def recover(_):
        calls.append(1)
        assert len(calls) == 1
        group(service(hw), 28*G, 32*G, G)
    fd, index = hw.acquire("lane", ["synthetic"], announce=stream, sleep=recover, timeout_s=5)
    hw.release("lane", index, fd)
    assert calls == [1]
    assert "memory unknown" in stream.getvalue()
    assert "memory.high" in stream.getvalue()
    assert hw.WAIT_LINE_RE.search(stream.getvalue())


def test_low_headroom_timeout_names_memory_not_just_free_host(hw):
    group(service(hw), 28*G, 32*G, 28*G-35*M)
    with pytest.raises(hw.PermitTimeout, match="cgroup headroom 35 MiB"):
        hw.acquire("lane", ["synthetic"], timeout_s=0)


def test_unknown_does_not_revoke_already_admitted_work(hw, monkeypatch):
    monkeypatch.setattr(hw, "_slot_held_by_ancestor", lambda kind: 0)
    monkeypatch.setattr(hw, "resources", lambda: pytest.fail("no readmission"))
    assert hw.acquire("lane", ["existing"]) == (None, 0)


def test_readonly_status_still_works_when_memory_unknown(hw, capsys):
    (service(hw) / "memory.high").unlink()
    assert hw.cmd_status(json_output=True) == 0
    assert '"mem_ok": false' in capsys.readouterr().out


def mountinfo(hw, tmp_path, monkeypatch, root_field):
    info = tmp_path / "mountinfo"
    info.write_text(f"30 25 0:26 {root_field} {hw.CGROUP_ROOT} rw,nosuid shared:4 - cgroup2 cgroup2 rw\n")
    monkeypatch.setattr(hw, "MOUNTINFO", info)


def test_namespace_mount_without_memory_files_is_unknown(hw, tmp_path, monkeypatch):
    # Корень namespace — подгруппа без memory-файлов: скрытый предок мог бы быть тесным.
    for child in hw.CGROUP_ROOT.iterdir():
        if child.is_dir():
            import shutil
            shutil.rmtree(child)
    (tmp_path / "membership").write_text("0::/\n")
    mountinfo(hw, tmp_path, monkeypatch, "/user.slice/hidden")
    res = hw.resources()
    assert res["mem_ok"] is False
    assert res["memory_unknown"] == "cgroup mount hides ancestors"


def test_full_mount_root_keeps_previous_behaviour(hw, tmp_path, monkeypatch):
    mountinfo(hw, tmp_path, monkeypatch, "/")
    group(service(hw), "max", 8*G, G)
    res = hw.resources()
    assert res["memory_unknown"] is None
    assert res["parent_head_mb"] == 7168


def test_child_without_memory_controller_uses_parent_limits(hw, tmp_path):
    parent = group(hw.CGROUP_ROOT / "system.slice/parent", 8*G, 9*G, G)
    child = parent / "child"
    child.mkdir()
    (tmp_path / "membership").write_text("0::/system.slice/parent/child\n")
    res = hw.resources()
    assert res["memory_unknown"] is None
    assert res["parent_head_mb"] is not None and res["parent_head_mb"] >= 7168 - 1024 * 32


def test_partially_missing_files_stay_unknown(hw):
    (service(hw) / "memory.high").unlink()
    res = hw.resources()
    assert res["mem_ok"] is False
    assert "memory.high missing" in res["memory_unknown"]


@pytest.mark.parametrize("kind", ["symlink", "fifo", "large"])
def test_memory_fact_must_be_small_regular_file(hw, tmp_path, kind):
    target = service(hw) / "memory.current"
    target.unlink()
    if kind == "symlink":
        zero = tmp_path / "zero"
        zero.write_text("0\n")
        target.symlink_to(zero)
    elif kind == "fifo":
        import os
        os.mkfifo(target)
    else:
        target.write_text("1" * 5000)
    res = hw.resources()
    assert res["mem_ok"] is False
    assert res["memory_unknown"] is not None


def test_escaped_mount_point_is_recognised(tmp_path, monkeypatch, hw):
    spaced = tmp_path / "cg root"
    spaced.mkdir()
    (tmp_path / "membership").write_text("0::/\n")
    monkeypatch.setattr(hw, "CGROUP_ROOT", spaced)
    info = tmp_path / "mountinfo"
    escaped = str(spaced).replace(" ", "\\040")
    info.write_text(f"30 25 0:26 /hidden\\040root {escaped} rw shared:4 master:1 - cgroup2 cgroup2 rw\n")
    monkeypatch.setattr(hw, "MOUNTINFO", info)
    res = hw.resources()
    assert res["mem_ok"] is False
    assert res["memory_unknown"] == "cgroup mount hides ancestors"


@pytest.mark.parametrize("content", ["", "garbage line\n", "30 25 0:26 / /elsewhere rw - cgroup2 cgroup2 rw\n"])
def test_missing_mount_entry_is_unknown(hw, tmp_path, monkeypatch, content):
    info = tmp_path / "mountinfo"
    info.write_text(content)
    monkeypatch.setenv("HW_PERMIT_MOUNTINFO", str(info))
    monkeypatch.setattr(hw, "MOUNTINFO", info)
    res = hw.resources()
    assert res["mem_ok"] is False
    assert res["memory_unknown"] == "cgroup mount hides ancestors"


def test_worker_lookup_does_not_block_on_fifo(hw, tmp_path):
    import os
    proc = tmp_path / "membership"
    proc.unlink()
    os.mkfifo(proc)
    res = hw.resources()  # не зависает: FIFO не читается
    assert res["mem_ok"] is False


def test_worker_service_dir_reads_membership_safely(hw, tmp_path):
    import os
    import signal
    proc = tmp_path / "membership"
    proc.unlink()
    os.mkfifo(proc)
    class Blocked(BaseException):  # не OSError: код не должен его проглотить
        pass
    def hang(*_):
        raise Blocked("membership read blocked on FIFO")
    old = signal.signal(signal.SIGALRM, hang)
    signal.alarm(5)
    try:
        found = hw._worker_service_dir()  # прежний read_text здесь зависал
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert found == hw.CGROUP_ROOT / "system.slice" / WORKER_SERVICE


# --- порог группы: половина своего потолка, но не больше MIN_AVAILABLE_MB -------


def test_half_of_small_limit_is_enough_headroom(hw):
    # CI-раннер: потолок службы 2 ГиБ, занято 400 МБ — запаса 3 ГиБ тут не бывает.
    group(service(hw), "max", 2*G, 400*M)
    assert hw.resources()["mem_ok"] is True


def test_small_service_below_half_limit_waits_naming_needed(hw):
    group(service(hw), "max", 2*G, 1200*M)  # запас 848 < половины потолка 1024
    res = hw.resources()
    assert res["mem_ok"] is False
    with pytest.raises(hw.PermitTimeout, match="нужно 1024"):
        hw.acquire("lane", ["synthetic"], timeout_s=0)


def test_big_service_keeps_full_min_available_threshold(hw):
    # Потолок 8 ГиБ: половина (4 ГиБ) больше порога — действует прежний 3072 МБ.
    group(service(hw), "max", 8*G, 6000*M)  # запас 2192 < 3072
    assert hw.resources()["mem_ok"] is False


def test_tight_parent_blocks_admission_despite_comfortable_child(hw):
    group(service(hw), "max", 2*G, 400*M)  # дочерней хватает (1648 >= 1024)
    group(service(hw).parent, "max", 20*G, 19000*M)  # родителю нет: 1480 < 3072
    res = hw.resources()
    assert res["parent_head_mb"] == 1480
    assert res["mem_ok"] is False


def test_wait_note_names_headroom_and_need_of_the_same_tightest_group(hw):
    # Ревью PR #454 (P2): подсказка брала минимум запаса из одной группы,
    # а порог — из другой. Оба числа подсказки — из самой тесной группы.
    group(service(hw), "max", 2*G, 400*M)  # дочерняя: запас 1648, нужно 1024
    group(service(hw).parent, "max", 20*G, 18000*M)  # родитель: запас 2480, нужно 3072
    with pytest.raises(hw.PermitTimeout) as caught:
        hw.acquire("lane", ["synthetic"], timeout_s=0)
    note = str(caught.value)
    assert "cgroup headroom 2480 MiB (нужно 3072)" in note
    assert "1648" not in note


def _ci_runner(hw):
    """Раннер CI в своей группе вне worker; worker забит, своя группа свободна."""
    group(service(hw), 28*G, 32*G, 28*G)
    group(hw.CGROUP_ROOT / "system.slice/system-hwci.slice", 16*G, 20*G, 2*G)
    group(hw.CGROUP_ROOT / "system.slice/system-hwci.slice/runner.service")
    hw.PROC_CGROUP.write_text("0::/system.slice/system-hwci.slice/runner.service\n")


def test_ci_outside_worker_ignores_full_worker(hw, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _ci_runner(hw)
    res = hw.resources()
    assert res["parent_head_mb"] == 14 * 1024
    assert res["mem_ok"] is True


def test_local_outside_worker_still_sees_full_worker(hw):
    _ci_runner(hw)
    res = hw.resources()
    assert res["parent_head_mb"] == 0
    assert res["mem_ok"] is False


def _real_membership(hw, monkeypatch, tmp_path, line):
    real = tmp_path / "real-cgroup"
    real.write_text(line)
    monkeypatch.setattr(hw, "REAL_PROC_CGROUP", real)


def test_own_cgroup_outside_worker_ignores_full_worker(hw, monkeypatch, tmp_path):
    monkeypatch.setenv("HW_PERMIT_OWN_CGROUP", "1")
    _real_membership(hw, monkeypatch, tmp_path, "0::/user.slice/user-1000.slice/user@1000.service/app.slice/x.service\n")
    _ci_runner(hw)
    assert hw._my_priority() == "local"
    res = hw.resources()
    assert res["parent_head_mb"] == 14 * 1024
    assert res["mem_ok"] is True


def test_own_cgroup_other_value_keeps_worker(hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_OWN_CGROUP", "yes")
    _ci_runner(hw)
    res = hw.resources()
    assert res["parent_head_mb"] == 0
    assert res["mem_ok"] is False


def test_own_cgroup_cannot_be_faked_from_under_worker(hw, monkeypatch, tmp_path):
    """Подложная HW_PERMIT_PROC_CGROUP не снимает worker: решает штатная принадлежность."""
    monkeypatch.setenv("HW_PERMIT_OWN_CGROUP", "1")
    _real_membership(hw, monkeypatch, tmp_path, f"0::/system.slice/{WORKER_SERVICE}/main\n")
    _ci_runner(hw)
    res = hw.resources()
    assert res["parent_head_mb"] == 0
    assert res["mem_ok"] is False


def test_own_cgroup_unreadable_real_membership_keeps_worker(hw, monkeypatch, tmp_path):
    monkeypatch.setenv("HW_PERMIT_OWN_CGROUP", "1")
    monkeypatch.setattr(hw, "REAL_PROC_CGROUP", tmp_path / "missing")
    _ci_runner(hw)
    assert hw.resources()["mem_ok"] is False


def test_own_cgroup_leaf_under_worker_counts_worker(hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_OWN_CGROUP", "1")
    group(service(hw), 28*G, 32*G, 28*G)
    group(service(hw) / "lane")
    hw.PROC_CGROUP.write_text(f"0::/system.slice/{WORKER_SERVICE}/lane\n")
    res = hw.resources()
    assert res["parent_head_mb"] == 0
    assert res["mem_ok"] is False


def test_ci_leaf_under_worker_counts_worker(hw, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    group(service(hw), 28*G, 32*G, 28*G)
    group(service(hw) / "lane")
    hw.PROC_CGROUP.write_text(f"0::/system.slice/{WORKER_SERVICE}/lane\n")
    res = hw.resources()
    assert res["parent_head_mb"] == 0
    assert res["mem_ok"] is False


def test_priority_env_ci_acts_like_github_actions(hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "ci")
    _ci_runner(hw)
    res = hw.resources()
    assert res["parent_head_mb"] == 14 * 1024
    assert res["mem_ok"] is True


def test_local_wait_reports_worker_cache_without_granting_early(hw, monkeypatch):
    worker = service(hw)
    group(worker, 16*G, 18*G, 16*G)
    (worker / "memory.stat").write_text(f"anon {4*G}\ninactive_file {6*G}\n")
    with pytest.raises(hw.PermitTimeout) as error:
        hw.acquire("tests", ["synthetic"], timeout_s=0)
    assert "слот не освободился" not in str(error.value)
    assert WORKER_SERVICE in str(error.value)
    assert "anon=4096 MiB, inactive_file=6144 MiB" in str(error.value)
    (worker / "memory.stat").write_text("anon broken\ninactive_file 0\n")
    with pytest.raises(hw.PermitTimeout) as error:
        hw.acquire("tests", ["synthetic"], timeout_s=0)
    assert "anon=" not in str(error.value)
    calls = []

    def recover(_):
        calls.append(1)
        assert calls == [1]
        group(worker, 16*G, 18*G, 10*G)

    fd, index = hw.acquire("tests", ["synthetic"], sleep=recover)
    hw.release("tests", index, fd)
    assert calls == [1]
