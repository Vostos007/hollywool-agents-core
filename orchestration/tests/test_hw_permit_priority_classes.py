"""Порядок классов и решение о месте без сети."""
import importlib.util
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


spec = importlib.util.spec_from_file_location("hw_permit_classes", Path(__file__).resolve().parent.parent / "hw_permit.py")
hp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hp)


@pytest.fixture(autouse=True)
def _private_slot_dir(tmp_path, monkeypatch):
    """Ни один тест не трогает живой каталог permit: acquire пишет журнал ожидания
    рядом со слотами (аудит П7), и тест без подмены писал бы в ~/.local/state."""
    monkeypatch.setattr(hp, "SLOT_DIR", tmp_path)


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setattr(hp, "SLOT_DIR", tmp_path)
    monkeypatch.setattr(hp, "_waiter_alive", lambda data: True)
    directory = tmp_path / "lane.waiters"
    directory.mkdir()

    def add(name, priority, since, urgent=False):
        path = directory / (name + ".json")
        path.write_text(json.dumps({"pid": os.getpid(), "priority": priority,
                                    "queue_since": since, "urgent": urgent}))
        return path
    return add


def test_four_classes_in_order(queue):
    paths = [queue(name, name, 10) for name in ("store", "ready", "agent", "night")]
    assert [hp._ahead("lane", path) for path in paths] == [0, 1, 2, 3]


def test_fifo_within_class(queue):
    later = queue("later", "agent", 20)
    earlier = queue("earlier", "agent", 10)
    assert hp._ahead("lane", later) == 1
    assert hp._ahead("lane", earlier) == 0


def test_old_names_fit_classes(queue):
    paths = [queue("urgent", "ci", 10, True), queue("ci", "ci", 10),
             queue("local", "local", 10), queue("night", "night", 10)]
    assert [hp._ahead("lane", path) for path in paths] == [0, 1, 2, 3]


@pytest.mark.parametrize("wait,spend,place", [(10, 15, "own"), (10.01, 15, "cloud"),
                                               (10.01, 15.01, "own")])
def test_cloud_threshold(wait, spend, place):
    assert hp.queue_place(wait, spend) == place


def test_unknown_class_rejected():
    with pytest.raises(ValueError, match="class"):
        hp.acquire("lane", ["test"], queue_class="unknown")


@pytest.mark.parametrize("name", ["urgent", "ci", "local"])
def test_legacy_names_accepted_as_class(monkeypatch, name):
    monkeypatch.setattr(hp, "_slot_held_by_ancestor", lambda kind: 0)
    assert hp.acquire("lane", ["test"], queue_class=name) == (None, 0)


@pytest.mark.parametrize("mine,other", [("agent", "ready"), (None, "store")])
def test_acquire_yields_to_higher_class(queue, monkeypatch, mine, other):
    path = queue("higher", "local", 1)
    data = json.loads(path.read_text())
    data["queue_class"] = other
    path.write_text(json.dumps(data))
    monkeypatch.setattr(hp, "SLOTS", {**hp.SLOTS, "lane": 1})
    monkeypatch.setattr(hp, "_slot_held_by_ancestor", lambda kind: None)
    monkeypatch.setattr(hp, "_my_priority", lambda: "local")
    monkeypatch.setattr(hp, "resources", lambda kind: {
        "mem_ok": True, "cpu_ok": True, "load_ok": True,
        "load1": 0, "cores": 1, "available_mb": 10000,
    })
    with pytest.raises(hp.PermitTimeout):
        hp.acquire("lane", ["test"], timeout_s=0, queue_class=mine)


# Each attempt uses an isolated slot directory and keeps the other process queued.
REQUESTS = {
    "store": {"queue_class": "store"},
    "ready": {"queue_class": "ready"},
    "agent": {"queue_class": "agent"},
    "night": {"queue_class": "night"},
    "legacy": {},
    "short": {"short_test": True},
    "ci": {"priority": "ci"},
    "urgent": {"urgent": True},
    "plan": {"plan": True},
    "night_ci": {"queue_class": "night", "priority": "ci"},
    "agent_ci": {"queue_class": "agent", "priority": "ci"},
}


@pytest.mark.parametrize("kind,left,right", [
    (kind, left, right)
    for kind in ("lane", "tests")
    for left in REQUESTS for right in REQUESTS
    if kind == "tests" or "urgent" not in (left, right)
])
def test_pair_makes_progress(tmp_path, monkeypatch, kind, left, right):
    monkeypatch.setattr(hp, "SLOT_DIR", tmp_path)
    monkeypatch.setattr(hp, "SLOTS", {**hp.SLOTS, kind: 1})
    monkeypatch.setattr(hp, "_slot_held_by_ancestor", lambda kind: None)
    monkeypatch.setattr(hp, "_waiter_identity", lambda data: True)
    monkeypatch.setattr(hp, "_consistent_room", lambda *args: (100000, 0))
    monkeypatch.setattr(hp, "_my_repo_run", lambda: ("", ""))
    monkeypatch.setattr(hp, "resources", lambda kind: {
        "mem_ok": True, "cpu_ok": True, "load_ok": True, "io_ok": True,
        "load1": 0, "cores": 1, "available_mb": 100000,
    })
    directory = hp._waiters_dir(kind)
    directory.mkdir()
    requests = [REQUESTS[left], REQUESTS[right]]
    paths = [directory / "first.json", directory / "second.json"]
    records = []
    for index, (path, request) in enumerate(zip(paths, requests)):
        record = {"pid": os.getpid(), "priority": request.get("priority", "local")}
        if request.get("short_test"):
            record["short_test"] = True
        if request.get("urgent"):
            record.update(urgent=True, priority="ci")
        if "queue_class" in request:
            record["queue_class"] = request["queue_class"]
        if request.get("plan"):
            record["queue_since"] = 100 + index
        records.append(json.dumps(record))
        path.write_text(records[-1])
        os.utime(path, (100 + index, 100 + index))

    def attempt(index):
        request, path = requests[index], paths[index]
        monkeypatch.setattr(hp, "_wait_here", lambda *args, **kwargs: path)
        monkeypatch.setattr(hp, "_my_priority", lambda: request.get("priority", "local"))
        try:
            return hp.acquire(kind, ["test"], timeout_s=0,
                              urgent=request.get("urgent", False),
                              queue_class=request.get("queue_class"),
                              plan={"created": 100 + index, "id": "test"} if request.get("plan") else None)
        except hp.PermitTimeout:
            path.write_text(records[index])
            os.utime(path, (100 + index, 100 + index))
            return None

    monkeypatch.setattr(hp.time, "time", lambda: 101)
    first = attempt(0)
    if first is None:
        second = attempt(1)
        assert second is not None, (left, right)
        winner, loser, held = 1, 0, second
    else:
        winner, loser, held = 0, 1, first
    assert attempt(loser) is None
    if kind == "tests" and (left, right) == ("legacy", "short"):
        assert winner == 1
    if kind == "tests" and (left, right) == ("plan", "short"):
        assert winner == 0
    if (left, right) == ("legacy", "night_ci"):
        assert winner == 0
    if (left, right) == ("store", "urgent"):
        assert winner == 1
    hp.release(kind, held[1], held[0])
    remaining = attempt(loser)
    assert remaining is not None
    hp.release(kind, remaining[1], remaining[0])


def test_acquire_returns_cloud_after_wait_even_if_slot_frees(queue, monkeypatch):
    clock = iter([0, 601])
    monkeypatch.setattr(hp, "time", SimpleNamespace(monotonic=lambda: next(clock),
                                                     strftime=time.strftime))
    monkeypatch.setattr(hp, "_slot_held_by_ancestor", lambda kind: None)
    monkeypatch.setattr(hp, "resources", lambda kind: {
        "mem_ok": True, "cpu_ok": True, "load_ok": True,
        "load1": 0, "cores": 1, "available_mb": 10000,
    })
    with pytest.raises(hp.PermitCloud):
        hp.acquire("lane", ["test"], spend_usd=15)


@pytest.mark.parametrize("extra", [{}, {"queue_class": "agent"}])
def test_short_test_cannot_keep_passing_an_old_waiter(tmp_path, monkeypatch, extra):
    monkeypatch.setattr(hp, "_waiter_alive", lambda data: True)
    directory = hp._waiters_dir("tests")
    directory.mkdir()
    long = directory / "long.json"
    short = directory / "short.json"
    long.write_text(json.dumps({"priority": "local", "pid": os.getpid(), **extra}))
    short.write_text(json.dumps({"priority": "local", "pid": os.getpid(), "short_test": True}))
    os.utime(long, (100, 100))
    for arrival, order in [(101, [1, 0]), (220, [0, 1]), (221, [0, 1])]:
        monkeypatch.setattr(hp.time, "time", lambda: arrival)
        os.utime(short, (arrival, arrival))
        assert [hp._ahead("tests", p, explicit_only=True) for p in (long, short)] == order


    # The same burst stops overtaking even if no new tasks arrive.
    os.utime(short, (101, 101))
    monkeypatch.setattr(hp.time, "time", lambda: 221)
    assert [hp._ahead("tests", p, explicit_only=True) for p in (long, short)] == [0, 1]


@pytest.mark.parametrize("cap,expected", [(None, False), (121, False), (120, True)])
def test_run_only_promotes_bounded_local_tests(monkeypatch, cap, expected):
    monkeypatch.delenv("HW_PERMIT_REQUIRE_PLAN", raising=False)
    monkeypatch.setattr(hp, "_ci_entry", lambda: False)
    monkeypatch.setattr(hp, "_my_priority", lambda: "local")
    seen = []

    def observe(*args, **kwargs):
        seen.append(kwargs.get("short_test", False))
        raise hp.PermitTimeout("probe")

    monkeypatch.setattr(hp, "acquire", observe)
    assert hp.cmd_run("tests", ["true"], max_runtime_s=cap) == 124
    assert seen == [expected]


def test_planned_waiter_cannot_claim_a_short_head_start():
    assert not hp._short_test("tests", {"short_test": True, "queue_since": 10})


@pytest.mark.parametrize("wait,peer,wins", [
    (119, "later", False),
    (120, "later", True),
    (125, "earlier", False),
    (125, "pressure", True),
    (125, "urgent", False),
    (125, "store", False),
])
def test_local_waiter_gets_a_turn_after_two_minutes(tmp_path, monkeypatch, wait, peer, wins):
    """One free slot after a long hold. Use a real lock and a controlled clock."""
    monkeypatch.setattr(hp, "SLOTS", {**hp.SLOTS, "tests": 1})
    monkeypatch.setattr(hp, "_slot_held_by_ancestor", lambda kind: None)
    monkeypatch.setattr(hp, "_my_priority", lambda: "local")
    monkeypatch.setattr(hp, "_my_repo_run", lambda: ("", ""))
    monkeypatch.setattr(hp, "_my_reserve_mb", lambda: 0)
    monkeypatch.setattr(hp, "_log_slot_wait_bg", lambda *args: None)
    monkeypatch.setattr(hp, "resources", lambda kind: {
        "mem_ok": True, "cpu_ok": True, "load_ok": True, "io_ok": True,
        "load1": 0, "cores": 1, "available_mb": 100000,
    })
    if peer == "pressure":
        resources = hp.resources
        monkeypatch.setattr(hp, "resources", lambda k: {**resources(k), "host_mem_psi": hp.TESTS_MAX_HOST_MEM_PSI})
        monkeypatch.setattr(hp, "_live_holders", lambda kind, skip_index=None: [{"priority": "ci"}])
    now = [0]
    monkeypatch.setattr(hp.time, "monotonic", lambda: now[0])
    slots = hp._free_slots
    monkeypatch.setattr(hp, "_free_slots", lambda *a, **kw: slots(*a, **kw) if now[0] else (None, None))
    directory = hp._waiters_dir("tests")
    ci = directory / "ci.json"

    def advance(_):
        mine = directory / f"{os.getpid()}.json"
        data = json.loads(mine.read_text())
        data["priority"] = "ci"
        if peer == "urgent":
            data["urgent"] = True
        if peer == "store":
            data["queue_class"] = "store"
        ci.write_text(json.dumps(data))
        stamp = mine.stat().st_mtime + (-1 if peer in ("earlier", "pressure") else 1)
        os.utime(ci, (stamp, stamp))
        now[0] = wait

    if wins:
        fd, index = hp.acquire("tests", ["job"], timeout_s=wait, sleep=advance)
        hp.release("tests", index, fd)
    else:
        with pytest.raises(hp.PermitTimeout):
            hp.acquire("tests", ["job"], timeout_s=wait, sleep=advance)
    assert ci.exists()


def test_ci_yields_only_while_older_local_turn_is_live(tmp_path, monkeypatch):
    monkeypatch.setattr(hp, "_my_priority", lambda: "local")
    monkeypatch.setattr(hp, "_my_repo_run", lambda: ("", ""))
    monkeypatch.setattr(hp, "_my_reserve_mb", lambda: 0)
    now = [120.0]
    monkeypatch.setattr(hp.time, "monotonic", lambda: now[0])
    local = hp._wait_here("tests", ["job"])
    os.utime(local, (10, 10))
    ci = local.with_name("ci.json")
    ci.write_text(json.dumps({**json.loads(local.read_text()), "priority": "ci"}))
    os.utime(ci, (11, 11))

    def ahead():
        return hp._ahead("tests", ci, explicit_only=True)

    assert ahead() == 0
    assert hp._refresh_test_turn(local, True)
    assert ahead() == 1
    assert hp._ahead("tests", local) == 0
    assert not hp._refresh_test_turn(local, False)
    assert ahead() == 0
    assert hp._refresh_test_turn(local, True)
    assert ahead() == 1
    now[0] += hp.TURN_LEASE_SECONDS + 1
    assert ahead() == 0
    assert hp._queue_since(local, json.loads(local.read_text())) == 10


def test_turn_refresh_preserves_visible_wait_and_ignores_blocked_ci(monkeypatch):
    monkeypatch.setattr(hp, "_my_priority", lambda: "local")
    monkeypatch.setattr(hp, "_my_repo_run", lambda: ("", ""))
    monkeypatch.setattr(hp, "_my_reserve_mb", lambda: 0)
    monkeypatch.setattr(hp, "_live_holders", lambda kind, skip_index=None: [] if skip_index == 0 else [{"priority": "ci"}])
    local = hp._wait_here("tests", ["job"])
    stamp = time.time() - 150
    os.utime(local, (stamp, stamp))
    ci = local.with_name("ci.json")
    data = {**json.loads(local.read_text()), "priority": "ci"}
    ci.write_text(json.dumps(data))
    os.utime(ci, (stamp - 1, stamp - 1))
    assert hp._refresh_test_turn(local, True)
    assert hp._waiters("tests")[-1]["waited_sec"] >= 150
    assert hp._ahead("tests", local) == 1
    assert hp._ahead("tests", local, serialize_ci=True) == 0
    assert hp._ahead("tests", local, serialize_ci=True, skip_index=0) == 1
    ci.write_text(json.dumps({**data, "queue_class": "ready"}))
    os.utime(ci, (stamp - 1, stamp - 1))
    assert hp._ahead("tests", local, serialize_ci=True) == 0
    ci.write_text(json.dumps({**data, "urgent": True}))
    assert hp._ahead("tests", local, serialize_ci=True) == 1
    monkeypatch.setattr(hp, "_waiter_identity", lambda data: None)
    assert not hp._refresh_test_turn(local, True)
    ci.write_text(json.dumps(data))
    os.utime(ci, (stamp - 1, stamp - 1))
    assert hp._ahead("tests", local) == 0
