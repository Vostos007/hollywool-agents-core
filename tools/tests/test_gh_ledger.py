"""gh-ledger: прозрачная обёртка над gh; сети нет, gh поддельный."""
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LEDGER = ROOT / "bin" / "gh-ledger"

FAKE_GH = '''#!/usr/bin/env -S python3 -I
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with Path(os.environ["FAKE_GH_LOG"]).open("a") as f:
    f.write(json.dumps(args) + "\\n")
if args[:2] == ["api", "rate_limit"]:
    print(json.dumps({"resources": {
        "core": {"remaining": int(os.environ.get("FAKE_CORE", "4900")),
                 "reset": int(os.environ.get("FAKE_RESET", "1893456000"))},
        "graphql": {"remaining": int(os.environ.get("FAKE_GQL", "4800")),
                    "reset": int(os.environ.get("FAKE_GQL_RESET", "1893459600"))}}}))
    raise SystemExit(0)
if args[:1] == ["fail"]:
    sys.stderr.write("boom\\n")
    raise SystemExit(9)
sys.stdout.write("OUT:" + sys.stdin.read())
sys.stderr.write("ERRMARK\\n")
raise SystemExit(int(os.environ.get("FAKE_RC", "0")))
'''


@pytest.fixture
def env(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "gh"
    fake.write_text(FAKE_GH)
    fake.chmod(0o755)
    # шим стоит в PATH раньше настоящего gh — его надо пропустить
    shimdir = tmp_path / "shimdir"
    shimdir.mkdir()
    (shimdir / "gh").write_text('#!/bin/bash\nexec gh-ledger exec -- "$@"\n')
    (shimdir / "gh").chmod(0o755)
    ledger = tmp_path / "ledger"
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("PATH", str(shimdir) + os.pathsep + str(bindir) + os.pathsep +
                       os.environ.get("PATH", ""))
    monkeypatch.setenv("HW_GH_LEDGER_DIR", str(ledger))
    monkeypatch.setenv("FAKE_GH_LOG", str(calls))
    for key in ("HW_RUN_JOB_ID", "GH_REPO", "HW_GH_REAL", "HW_GH_LEDGER_DEPTH",
                "FAKE_RC", "FAKE_CORE", "FAKE_RESET", "FAKE_GQL"):
        monkeypatch.delenv(key, raising=False)

    def run(*args, cwd=None, input_text="", timeout=30):
        return subprocess.run([str(LEDGER), "exec", "--", *args], text=True,
                              capture_output=True, input=input_text, cwd=cwd,
                              timeout=timeout)

    def records():
        out = []
        if not ledger.is_dir():
            return out
        for path in sorted(ledger.glob("*.jsonl")):
            for raw in path.read_text(encoding="utf-8").splitlines():
                if raw.strip():
                    out.append(json.loads(raw))
        return out

    def calls_log():
        if not calls.exists():
            return []
        return [json.loads(x) for x in calls.read_text().splitlines() if x.strip()]

    return run, records, calls_log, ledger


def test_exec_is_transparent(env):
    run, records, _, _ = env
    os.environ["FAKE_RC"] = "7"
    try:
        p = run("sh-echo", input_text="hello-stdin")
    finally:
        del os.environ["FAKE_RC"]
    assert p.returncode == 7
    assert p.stdout == "OUT:hello-stdin"
    assert "ERRMARK" in p.stderr
    calls = [r for r in records() if r.get("kind") == "call"]
    assert len(calls) == 1
    assert calls[0]["cmd"] == "sh-echo"
    assert calls[0]["rc"] == 7
    assert isinstance(calls[0]["duration_ms"], int)
    assert calls[0]["ts"] > 0


def test_shim_is_skipped_and_job_id_recorded(env):
    run, records, calls_log, _ = env
    os.environ["HW_RUN_JOB_ID"] = "job-42"
    try:
        p = run("pr", "list")
    finally:
        del os.environ["HW_RUN_JOB_ID"]
    assert p.returncode == 0
    # первый вызов в пустом журнале запускает фоновый снимок «api rate_limit»;
    # под нагрузкой он успевает записаться до проверки — его не считаем
    own = [c for c in calls_log() if c[:2] != ["api", "rate_limit"]]
    assert own == [["pr", "list"]]  # шим не позван — иначе была бы рекурсия
    calls = [r for r in records() if r.get("kind") == "call"]
    assert calls[0]["caller"] == "job-42"
    assert calls[0]["job"] == "job-42"


def fake_proc(root, pids):
    """pids: {pid: (Name, PPid)} — только status, как читает gh-ledger."""
    for pid, (name, ppid) in pids.items():
        d = Path(root) / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "status").write_text(f"Name:\t{name}\nPPid:\t{ppid}\n", encoding="utf-8")


def test_same_unit_different_sessions_different_caller(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "tools"))
    import gh_ledger
    monkeypatch.delenv("HW_RUN_JOB_ID", raising=False)
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    # юнит один у всех сессий хоста — раньше это склеивало их в одного caller
    (proc / "self" / "cgroup").write_text(
        "0::/system.slice/orca-worker.service/gh\n", encoding="utf-8")
    fake_proc(proc, {1001: ("bash", 1002), 1002: ("claude", 1)})
    fake_proc(proc, {2001: ("bash", 2002), 2002: ("node", 1)})
    dir_a = tmp_path / "hollywool-ru"
    dir_b = tmp_path / "hollywool-agents"
    dir_a.mkdir()
    dir_b.mkdir()
    monkeypatch.chdir(dir_a)
    id_a = gh_ledger.caller_identity(proc_root=str(proc), start_pid=1001)
    monkeypatch.chdir(dir_b)
    id_b = gh_ledger.caller_identity(proc_root=str(proc), start_pid=2001)
    assert id_a["unit"] == id_b["unit"] == "orca-worker.service"
    assert id_a["agent_pid"] == 1002
    assert id_b["agent_pid"] == 2002
    assert id_a["caller"] == "orca-worker.service 1002 hollywool-ru"
    assert id_b["caller"] == "orca-worker.service 2002 hollywool-agents"
    assert id_a["caller"] != id_b["caller"]
    assert id_a["chain"] == "bash>claude"
    assert id_b["chain"] == "bash>node"
    assert id_a["job"] is None and id_a["cwd"] == "hollywool-ru"
    # с нарядом caller — сам наряд, остальные поля остаются в строке
    monkeypatch.setenv("HW_RUN_JOB_ID", "job-7")
    id_job = gh_ledger.caller_identity(proc_root=str(proc), start_pid=1001)
    assert id_job["caller"] == "job-7" and id_job["job"] == "job-7"
    assert id_job["unit"] == "orca-worker.service"


def test_agent_pid_prefers_far_agent_session(tmp_path, monkeypatch):
    """claude за python3 — агентом считается claude; интерпретатор только fallback."""
    sys.path.insert(0, str(ROOT / "tools"))
    import gh_ledger
    monkeypatch.delenv("HW_RUN_JOB_ID", raising=False)
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "cgroup").write_text(
        "0::/system.slice/orca-worker.service/x\n", encoding="utf-8")
    # ветка 1: claude → python3 → bash → gh; ветка 2: тот же claude → другой python3 → gh
    fake_proc(proc, {5001: ("bash", 5002), 5002: ("python3", 5000),
                     5003: ("python3", 5000), 5000: ("claude", 1)})
    id_a = gh_ledger.caller_identity(proc_root=str(proc), start_pid=5001)
    id_b = gh_ledger.caller_identity(proc_root=str(proc), start_pid=5003)
    assert id_a["agent_pid"] == id_b["agent_pid"] == 5000
    assert id_a["caller"] == id_b["caller"]  # один и тот же владелец-сессия
    assert id_a["chain"] == "bash>python3>claude"


def test_repo_from_git_toplevel_and_repo_flag(env, tmp_path):
    run, records, _, _ = env
    repo_dir = tmp_path / "some-project"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True,
                   capture_output=True)
    run("pr", "view", cwd=str(repo_dir))
    run("run", "list", "--repo", "owner/hollywool-agents")
    calls = [r for r in records() if r.get("kind") == "call"]
    assert calls[0]["repo"] == "some-project"
    assert calls[1]["repo"] == "hollywool-agents"


def test_secrets_never_reach_ledger(env):
    run, records, _, _ = env
    run("api", "-f", "body=SECRET123", "--jq", ".x", "/repos/o/r/actions/runs")
    run("pr", "create", "--title", "t", "--body", "SECRET123")
    run("auth", "token")
    blob = json.dumps(records())
    assert "SECRET123" not in blob
    assert '".x"' not in blob
    cmds = {r["cmd"] for r in records() if r.get("kind") == "call"}
    # -f задан → метод по умолчанию POST, а не GET
    assert cmds == {"api POST /repos/:o/:r/actions/runs", "pr create", "auth token"}


def test_api_include_and_jq_flags_never_leak_values(env):
    """-i — булев флаг, -q/--jq едят значение: в журнале только метод и путь."""
    run, records, _, _ = env
    run("api", "-i", "-f", "body=SECRET", "/user")
    run("api", "-q", ".x", "--jq", ".y", "/repos/a/b/pulls?state=open")
    blob = json.dumps(records())
    for forbidden in ("SECRET", ".x", ".y", "state=open"):
        assert forbidden not in blob, forbidden
    cmds = {r["cmd"] for r in records() if r.get("kind") == "call"}
    assert cmds == {"api POST /user", "api GET /repos/:o/:r/pulls"}


def test_api_short_cluster_flags_never_leak(env):
    """P1: склеенный кластер -iH — H ест значение, путь остаётся путём."""
    run, records, _, _ = env
    p = run("api", "-iH", "Authorization: Bearer FAKE/TOKEN", "/user")
    assert p.returncode == 0
    blob = json.dumps(records())
    for forbidden in ("FAKE", "Bearer", "Authorization"):
        assert forbidden not in blob, forbidden
    cmds = [r["cmd"] for r in records() if r.get("kind") == "call"]
    assert cmds == ["api GET /user"]


def test_api_flag_value_forms_never_leak(env):
    """-H отдельным словом, --header=, -fbody=, -F, --raw-field=: значений нет."""
    run, records, _, _ = env
    run("api", "-H", "X-Secret: 1", "/user")
    run("api", "--header=X-Secret: 1", "/user")
    body_marker = "TEST-BODY"
    run("api", f"-fbody={body_marker}", "/user")
    run("api", "-F", "file=@x", "/user")
    run("api", "--raw-field=a=bSECRET", "/user")
    blob = json.dumps(records())
    assert "SECRET" not in blob
    assert "X-Secret" not in blob
    assert body_marker not in blob
    cmds = [r["cmd"] for r in records() if r.get("kind") == "call"]
    assert cmds == ["api GET /user", "api GET /user", "api POST /user",
                    "api POST /user", "api POST /user"]


def test_api_method_forms(env):
    """P2: --method=DELETE/-XPOST/-X POST/--method POST/--field=/-fbody=."""
    run, records, _, _ = env
    run("api", "--method=DELETE", "/user")
    run("api", "-XPOST", "/user")
    run("api", "-X", "POST", "/user")
    run("api", "--method", "POST", "/user")
    run("api", "--field=body=value", "/user")
    run("api", "-fbody=x", "/user")
    cmds = [r["cmd"] for r in records() if r.get("kind") == "call"]
    assert cmds == ["api DELETE /user", "api POST /user", "api POST /user",
                    "api POST /user", "api POST /user", "api POST /user"]


def test_api_method_outside_whitelist_masked(env):
    """Метод вне GET/POST/PUT/PATCH/DELETE/HEAD — заглушка, не значение."""
    run, records, _, _ = env
    run("api", "-X", "TRACE", "/user")
    blob = json.dumps(records())
    assert "TRACE" not in blob
    cmds = [r["cmd"] for r in records() if r.get("kind") == "call"]
    assert cmds == ["api <?> /user"]


def test_api_path_without_slash(env):
    """P2: путь без «/» — первое позиционное слово за барьером."""
    run, records, _, _ = env
    run("api", "user")
    run("api", "rate_limit")
    cmds = [r["cmd"] for r in records() if r.get("kind") == "call"]
    assert cmds == ["api GET user", "api GET rate_limit"]


def test_fifo_ledger_file_does_not_hang(env):
    """P2: FIFO под дневным файлом журнала — gh не ждёт и не падает."""
    run, _, _, ledger = env
    ledger.mkdir()
    os.mkfifo(day_path(ledger, time.time()))
    t0 = time.monotonic()
    p = run("pr", "list", timeout=5)
    assert time.monotonic() - t0 < 5
    assert p.returncode == 0
    assert p.stdout == "OUT:"
    assert "Traceback" not in p.stderr


def test_unknown_second_word_masked(env):
    """Второе слово вне белого списка gh → <?>; позиционные значения не пишутся."""
    run, records, _, _ = env
    run("myext", "SECRET123")
    run("pr", "view", "12345")
    blob = json.dumps(records())
    assert "SECRET123" not in blob
    cmds = {r["cmd"] for r in records() if r.get("kind") == "call"}
    assert cmds == {"myext <?>", "pr view"}


def test_ledger_unwritable_does_not_break_gh(env, tmp_path):
    run, _, _, ledger = env
    ledger.mkdir()
    ledger.chmod(0o500)
    try:
        p = run("pr", "list")
    finally:
        ledger.chmod(0o700)
    assert p.returncode == 0
    assert p.stdout == "OUT:"
    assert "Traceback" not in p.stderr


def test_flock_oserror_keeps_gh_rc(tmp_path, monkeypatch):
    """Любое исключение журнала (flock, open, OSError, JSON) не ломает вызов gh."""
    sys.path.insert(0, str(ROOT / "tools"))
    import fcntl
    import gh_ledger
    fast = tmp_path / "gh"
    fast.write_text("#!/bin/sh\nexit 7\n")
    fast.chmod(0o755)
    monkeypatch.setenv("HW_GH_REAL", str(fast))
    monkeypatch.setenv("HW_GH_LEDGER_DIR", str(tmp_path / "ledger"))
    for key in ("HW_RUN_JOB_ID", "GH_REPO", "HW_GH_LEDGER_DEPTH"):
        monkeypatch.delenv(key, raising=False)

    def boom(*_args, **_kwargs):
        raise OSError("flock is broken")

    monkeypatch.setattr(fcntl, "flock", boom)
    assert gh_ledger.cmd_exec(["pr", "list"]) == 7  # rc настоящего gh сохранён


def test_ledger_skips_write_when_lock_held(env):
    """Замок дневного файла занят: запись ждёт ~2 с и пропускается, gh жив."""
    run, records, _, ledger = env
    ledger.mkdir()
    fd = os.open(day_path(ledger, time.time()), os.O_CREAT | os.O_WRONLY, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        t0 = time.monotonic()
        p = run("pr", "list", timeout=20)
        waited = time.monotonic() - t0
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert p.returncode == 0
    assert p.stdout == "OUT:"
    assert waited >= 1.0  # честно подождал и пошёл дальше, а не завис
    assert not [r for r in records() if r.get("kind") == "call"]


def test_limit_snapshot_at_most_once_per_60s(env):
    run, records, calls_log, _ = env
    for _ in range(20):
        assert run("pr", "list").returncode == 0
    deadline = time.time() + 5
    limits = []
    while time.time() < deadline:
        limits = [r for r in records() if r.get("kind") == "limit"]
        if limits:
            break
        time.sleep(0.05)
    assert limits, "снимок лимита не записан"
    assert limits[0]["core_remaining"] == 4900
    assert limits[0]["graphql_remaining"] == 4800
    assert limits[0]["core_reset"] == 1893456000
    assert limits[0]["graphql_reset"] == 1893459600
    assert len([c for c in calls_log() if c[:2] == ["api", "rate_limit"]]) == 1


def day_path(ledger_dir, ts):
    name = time.strftime("%Y-%m-%d", time.gmtime(ts))
    return Path(ledger_dir) / f"{name}.jsonl"


def write_events(ledger_dir, events):
    for rec in events:
        path = day_path(ledger_dir, rec["ts"])
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def test_top_accounted_spent_and_polling(env):
    _, _, _, ledger = env
    ledger.mkdir(parents=True)
    base = time.time() - 3600
    events = [
        {"ts": base + 10, "kind": "call", "caller": "alpha", "repo": "r", "cmd": "pr checks", "rc": 0, "duration_ms": 1},
        {"ts": base + 11, "kind": "call", "caller": "alpha", "repo": "r", "cmd": "pr checks", "rc": 0, "duration_ms": 1},
        {"ts": base + 12, "kind": "call", "caller": "alpha", "repo": "r", "cmd": "pr checks", "rc": 0, "duration_ms": 1},
        {"ts": base + 300, "kind": "call", "caller": "alpha", "repo": "r", "cmd": "run list", "rc": 0, "duration_ms": 1},
        {"ts": base + 50, "kind": "limit", "core_remaining": 4900, "core_reset": 1893456000, "graphql_remaining": 4800},
        {"ts": base + 600, "kind": "limit", "core_remaining": 4800, "core_reset": 1893456000, "graphql_remaining": 4800},
    ]
    for i in range(12):
        events.append({"ts": base + 100 + 60 * i, "kind": "call", "caller": "poller",
                       "repo": "hollywool-agents", "cmd": "pr checks", "rc": 0, "duration_ms": 1})
    write_events(ledger, events)
    p = subprocess.run([str(LEDGER), "top", "--since", "2h"], text=True,
                       capture_output=True, timeout=30)
    assert p.returncode == 0
    lines = p.stdout.splitlines()
    assert len(lines) <= 20
    assert any("alpha 4" in ln and "pr checks×3" in ln for ln in lines)
    assert any("ЛИМИТ core: потрачено ~100" in ln and "через gh ~1" in ln
               and "мимо gh ~99" in ln for ln in lines)
    assert any(ln.startswith("ОПРОС: poller pr checks") and "12 раз" in ln and "~60 с" in ln
               for ln in lines)


def test_top_unaccounted_core_mentions_unverified_candidates(env):
    _, _, _, ledger = env
    ledger.mkdir(parents=True)
    base = time.time() - 60
    write_events(ledger, [
        {"ts": base, "kind": "limit", "core_remaining": 100, "core_reset": 1893456000},
        {"ts": base + 30, "kind": "limit", "core_remaining": 90, "core_reset": 1893456000},
    ])
    p = subprocess.run([str(LEDGER), "top"], text=True, capture_output=True, timeout=30)
    assert p.returncode == 0
    line = next(line for line in p.stdout.splitlines() if line.startswith("ЛИМИТ core:"))
    assert "мимо gh ~10" in line
    assert "возможные источники" in line and "MCP github-gh" in line
    assert "не подтверждены" in line


def test_top_empty_window(env):
    _, _, _, ledger = env
    ledger.mkdir(parents=True)
    p = subprocess.run([str(LEDGER), "top"], text=True, capture_output=True, timeout=30)
    assert p.returncode == 0
    assert "журнал пуст" in p.stdout


def test_top_rate_per_caller_and_single_snapshot_line(env):
    """скорость N/мин за окно; при <2 снимках — одна строка ЛИМИТ без доли."""
    _, _, _, ledger = env
    ledger.mkdir(parents=True)
    now = time.time()
    events = [{"ts": now - 60 + i, "kind": "call", "caller": "alpha",
               "repo": "r", "cmd": "pr checks", "rc": 0, "duration_ms": 1}
              for i in range(3)]
    events.append({"ts": now - 30, "kind": "limit", "core_remaining": 4900,
                   "core_reset": 1893456000, "graphql_remaining": 4800})
    write_events(ledger, events)
    p = subprocess.run([str(LEDGER), "top", "--since", "90s"], text=True,
                       capture_output=True, timeout=30)
    lines = p.stdout.splitlines()
    # 3 вызова за окно 90 с (1,5 мин) → 2/мин; pr checks — GraphQL, core 0
    assert any(ln.startswith("alpha 3 (2/мин, core 0)") and "pr checks×3" in ln for ln in lines)
    assert any("ЛИМИТ: снимков 1 (<2)" in ln and "мимо" not in ln for ln in lines)


def test_classify_call_queue():
    """Очередь вызова по cmd: тратит ли вызов REST core."""
    sys.path.insert(0, str(ROOT / "tools"))
    import gh_ledger
    cases = [
        # GraphQL: pr/issue почти целиком, repo только view, api graphql
        ("pr view", "graphql"), ("pr list", "graphql"),
        ("pr create", "graphql"), ("pr checks", "graphql"),
        ("pr edit", "graphql"), ("pr merge", "graphql"),
        ("issue view", "graphql"), ("issue list", "graphql"),
        ("repo view", "graphql"), ("repo list", "graphql"),
        ("api POST graphql", "graphql"), ("api GET graphql", "graphql"),
        # REST core: run/release/… и api с обычным путём
        ("api GET repos/:o/:r/pulls", "core"),
        ("api POST /user", "core"),
        ("run list", "core"), ("run view", "core"),
        ("label create", "core"), ("auth status", "core"),
        ("release list", "core"),
        ("api GET <?>", "core"), ("api", "core"),
        # бесплатное: rate_limit, auth, локальные команды
        ("api GET rate_limit", "free"),
        ("label list", "graphql"),
        # REST search — отдельная очередь, core не тратит
        ("api GET search/code", "free"), ("api GET /search/issues", "free"),
        ("api search/repositories", "free"), ("api /search/users", "free"),
        ("api GET searching/x", "core"),
        ("auth token", "free"), ("auth <?>", "free"), ("auth", "free"),
        # неизвестная подкоманда — осторожно core; пустой cmd — не падает
        ("myext <?>", "core"), ("sh-echo", "core"),
        ("", "free"), (None, "free"),
    ]
    for cmd, want in cases:
        assert gh_ledger.classify_call(cmd) == want, cmd


def test_top_limit_splits_core_and_graphql(env):
    """ЛИМИТ сравнивает расход core только с core-вызовами; graphql отдельно."""
    _, _, _, ledger = env
    ledger.mkdir(parents=True)
    base = time.time() - 3600
    events = [{"ts": base + 110 + i, "kind": "call", "caller": "agent-a",
               "repo": "r", "cmd": "pr view", "rc": 0, "duration_ms": 1}
              for i in range(3)]
    events += [{"ts": base + 120 + i, "kind": "call", "caller": "agent-b",
                "repo": "r", "cmd": "run list", "rc": 0, "duration_ms": 1}
               for i in range(4)]
    events.append({"ts": base + 130, "kind": "call", "caller": "agent-b",
                   "repo": "r", "cmd": "api GET rate_limit", "rc": 0, "duration_ms": 1})
    events.append({"ts": base + 40, "kind": "limit", "core_remaining": 100,
                   "core_reset": 1893456000, "graphql_remaining": 200,
                   "graphql_reset": 1893459600})
    events.append({"ts": base + 600, "kind": "limit", "core_remaining": 90,
                   "core_reset": 1893456000, "graphql_remaining": 197,
                   "graphql_reset": 1893459600})
    write_events(ledger, events)
    p = subprocess.run([str(LEDGER), "top", "--since", "2h"], text=True,
                       capture_output=True, timeout=30)
    assert p.returncode == 0
    lines = p.stdout.splitlines()
    # core 100→90: потрачено 10, из них через gh только 4 run list
    assert any("ЛИМИТ core: потрачено ~10" in ln and "через gh ~4" in ln
               and "мимо gh ~6" in ln for ln in lines)
    # graphql 200→197 и 3 вызова pr view
    assert any(ln.startswith("graphql: потрачено ~3") and "вызовов gh 3" in ln
               for ln in lines)
    # по caller — сколько вызовов тратят core
    assert any(ln.startswith("agent-a 3 (") and "core 0" in ln for ln in lines)
    assert any(ln.startswith("agent-b 5 (") and "core 4" in ln for ln in lines)


def _top_lines(ledger, events):
    write_events(ledger, events)
    p = subprocess.run([str(LEDGER), "top", "--since", "2h"], text=True,
                       capture_output=True, timeout=30)
    assert p.returncode == 0
    return p.stdout.splitlines()


def _call(ts, cmd):
    return {"ts": ts, "kind": "call", "caller": "a", "repo": "r", "cmd": cmd,
            "rc": 0, "duration_ms": 1}


def _lim(ts, core, reset=1893456000, **extra):
    return {"ts": ts, "kind": "limit", "core_remaining": core,
            "core_reset": reset, **extra}


def test_top_calls_outside_snapshot_span_are_not_counted(env):
    """Вызов gh до первого снимка не вычитается из расхода между снимками:
    один вызов gh до снимков и один внешний запрос между ними — мимо gh ~1."""
    _, _, _, ledger = env
    ledger.mkdir(parents=True)
    base = time.time() - 3600
    lines = _top_lines(ledger, [
        _call(base + 10, "run list"),    # до первого снимка — не в окне
        _lim(base + 50, 100),
        _call(base + 100, "run list"),   # внутри окна
        _lim(base + 600, 98),            # потрачено 2: 1 через gh, 1 мимо
        _call(base + 900, "run list"),   # после последнего снимка — не в окне
    ])
    assert any("ЛИМИТ core: потрачено ~2" in ln and "через gh ~1" in ln
               and "мимо gh ~1" in ln for ln in lines), lines


def test_top_windows_counted_separately_and_summed(env):
    _, _, _, ledger = env
    ledger.mkdir(parents=True)
    base = time.time() - 3600
    lines = _top_lines(ledger, [
        _lim(base + 10, 100, reset=1000), _call(base + 20, "run list"),
        _lim(base + 30, 95, reset=1000),
        _call(base + 40, "run list"),    # между окнами — не считается
        _lim(base + 50, 200, reset=2000), _call(base + 60, "run list"),
        _call(base + 61, "run list"), _lim(base + 70, 190, reset=2000),
    ])
    # окна: 5 потрачено/1 вызов + 10 потрачено/2 вызова
    assert any("потрачено ~15" in ln and "через gh ~3" in ln
               and "мимо gh ~12" in ln for ln in lines), lines


def test_top_single_snapshot_window_is_skipped_and_no_data_not_zero(env):
    _, _, _, ledger = env
    ledger.mkdir(parents=True)
    base = time.time() - 3600
    lines = _top_lines(ledger, [
        _call(base + 20, "run list"),
        _lim(base + 10, 100, reset=1000), _lim(base + 30, 90, reset=2000),
    ])
    assert any(ln.startswith("ЛИМИТ core: нет данных") for ln in lines), lines
    assert not any("потрачено ~0" in ln for ln in lines)


def test_top_graphql_grouped_by_graphql_reset_and_old_records_skipped(env):
    _, _, _, ledger = env
    ledger.mkdir(parents=True)
    base = time.time() - 3600
    # один core_reset, два graphql-окна: падение между окнами не расход
    lines = _top_lines(ledger, [
        _call(base + 5, "pr view"),
        _lim(base + 10, 100, graphql_remaining=50, graphql_reset=10),
        _lim(base + 20, 99, graphql_remaining=45, graphql_reset=10),
        _lim(base + 30, 98, graphql_remaining=40, graphql_reset=20),
        _lim(base + 40, 97, graphql_remaining=30, graphql_reset=20),
    ])
    assert any(ln.startswith("graphql: потрачено ~15") for ln in lines), lines


def test_top_graphql_estimate_shown_without_core_window(env):
    """Окна core нет (разные core_reset), а GraphQL-окно есть: оценка GraphQL печатается."""
    _, _, _, ledger = env
    ledger.mkdir(parents=True)
    base = time.time() - 3600
    lines = _top_lines(ledger, [
        _call(base + 5, "pr view"),
        _lim(base + 10, 100, reset=1000, graphql_remaining=50, graphql_reset=10),
        _lim(base + 20, 90, reset=2000, graphql_remaining=45, graphql_reset=10),
    ])
    assert any(ln.startswith("ЛИМИТ core: нет данных") for ln in lines), lines
    assert any(ln.startswith("graphql: потрачено ~5") for ln in lines), lines


def test_top_graphql_old_records_without_reset_are_skipped(env):
    """Старые записи без graphql_reset не считаются (core_reset не подставляется)."""
    _, _, _, ledger = env
    ledger.mkdir(parents=True)
    base = time.time() - 3600
    lines = _top_lines(ledger, [
        _lim(base + 10, 100, graphql_remaining=50),
        _lim(base + 20, 99, graphql_remaining=45),
    ])
    assert any(ln.startswith("graphql: вызовов gh") and "потрачено" not in ln
               for ln in lines), lines


def test_top_graphql_line_without_graphql_snapshots(env):
    """Нет graphql_remaining в снимках — только число graphql-вызовов gh."""
    _, _, _, ledger = env
    ledger.mkdir(parents=True)
    base = time.time() - 3600
    events = [
        {"ts": base + 10, "kind": "call", "caller": "a", "repo": "r",
         "cmd": "pr view", "rc": 0, "duration_ms": 1},
        {"ts": base + 40, "kind": "limit", "core_remaining": 100,
         "core_reset": 1893456000},
        {"ts": base + 600, "kind": "limit", "core_remaining": 90,
         "core_reset": 1893456000},
    ]
    write_events(ledger, events)
    p = subprocess.run([str(LEDGER), "top", "--since", "2h"], text=True,
                       capture_output=True, timeout=30)
    lines = p.stdout.splitlines()
    assert any(ln.startswith("graphql: вызовов gh 1") and "потрачено" not in ln
               for ln in lines)


def test_find_real_gh_prefers_gh_real_beside_shim(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "tools"))
    import gh_ledger
    shimdir = tmp_path / "shimdir"
    shimdir.mkdir()
    (shimdir / "gh").write_text('#!/bin/bash\nexec gh-ledger exec -- "$@"\n')
    (shimdir / "gh").chmod(0o755)
    real = shimdir / "gh-real"
    real.write_text("#!/bin/sh\nexit 0\n")
    real.chmod(0o755)
    other = tmp_path / "other"
    other.mkdir()
    (other / "gh").write_text("#!/bin/sh\nexit 0\n")
    (other / "gh").chmod(0o755)
    monkeypatch.delenv("HW_GH_REAL", raising=False)
    monkeypatch.setenv("PATH", str(shimdir) + os.pathsep + str(other))
    assert gh_ledger.find_real_gh() == str(real)


def test_hw_gh_real_pointing_at_our_shim_is_ignored(env, monkeypatch):
    """HW_GH_REAL на наш шим: игнорируется, рекурсивной цепочки нет."""
    sys.path.insert(0, str(ROOT / "tools"))
    import gh_ledger
    run, records, calls_log, _ = env
    shim = Path(os.environ["PATH"].split(os.pathsep)[0]) / "gh"
    monkeypatch.setenv("HW_GH_REAL", str(shim))
    assert gh_ledger.find_real_gh() != str(shim)  # наш шим не возвращается
    p = run("pr", "list", timeout=15)
    assert p.returncode == 0
    assert calls_log() == [["pr", "list"]]  # один вызов настоящего gh
    assert [r for r in records() if r.get("kind") == "call"]


def test_depth_guard_execs_real_gh_without_journal(env, monkeypatch):
    """HW_GH_LEDGER_DEPTH>=1: сразу exec настоящего gh, без строки журнала."""
    run, records, calls_log, _ = env
    monkeypatch.setenv("HW_GH_LEDGER_DEPTH", "1")
    p = run("pr", "list")
    assert p.returncode == 0
    assert p.stdout == "OUT:"
    assert calls_log() == [["pr", "list"]]
    assert not [r for r in records() if r.get("kind") == "call"]


def test_exec_prefers_gh_real_beside_shim(tmp_path, monkeypatch):
    """шим в PATH, рядом с ним gh-real: exec зовёт его, а не gh дальше по PATH."""
    shimdir = tmp_path / "shimdir"
    shimdir.mkdir()
    (shimdir / "gh").write_text('#!/bin/bash\nexec gh-ledger exec -- "$@"\n')
    (shimdir / "gh").chmod(0o755)
    real = shimdir / "gh-real"
    real.write_text(FAKE_GH)
    real.chmod(0o755)
    wrongdir = tmp_path / "wrong"
    wrongdir.mkdir()
    (wrongdir / "gh").write_text("#!/bin/sh\necho WRONG\n")
    (wrongdir / "gh").chmod(0o755)
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    # Свежая метка снимка: иначе exec в фоне зовёт gh-real api rate_limit, и под
    # нагрузкой CI этот вызов попадает в calls раньше чтения (гонка, 27.11).
    (ledger / ".limit-stamp").write_text(f"{time.time():.6f}")
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("PATH", str(shimdir) + os.pathsep + str(wrongdir) +
                        os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("HW_GH_LEDGER_DIR", str(ledger))
    monkeypatch.setenv("FAKE_GH_LOG", str(calls))
    for key in ("HW_RUN_JOB_ID", "GH_REPO", "HW_GH_REAL"):
        monkeypatch.delenv(key, raising=False)
    p = subprocess.run([str(LEDGER), "exec", "--", "pr", "list"], text=True,
                       capture_output=True, input="", timeout=30)
    assert p.returncode == 0
    assert p.stdout == "OUT:"  # ответил gh-real, а не wrong/gh
    entries = [json.loads(x) for x in calls.read_text().splitlines() if x.strip()]
    assert entries == [["pr", "list"]]


def test_redact_cmd_units():
    sys.path.insert(0, str(ROOT / "tools"))
    import gh_ledger
    cases = [
        (["api", "/repos/o/r/actions/runs?per_page=100"], "api GET /repos/:o/:r/actions/runs"),
        (["api", "GET", "/repos/o/r/commits/" + "a" * 40], "api GET /repos/:o/:r/commits/:sha"),
        (["api", "-X", "POST", "/repos/o/r/issues/12345"], "api POST /repos/:o/:r/issues/:n"),
        (["api", "graphql"], "api GET graphql"),
        (["api", "-i", "-f", "body=SECRET", "/user"], "api POST /user"),
        (["api", "-q", ".x", "/user"], "api GET /user"),
        (["api", "-F", "a=b", "--input", "-", "/user"], "api POST /user"),
        (["api", "-H", "X: 1", "/user"], "api GET /user"),
        (["api", "-iH", "Authorization: Bearer FAKE/TOKEN", "/user"], "api GET /user"),
        (["api", "--header=X-Secret: 1", "/user"], "api GET /user"),
        (["api", "--method=DELETE", "/user"], "api DELETE /user"),
        (["api", "-XPOST", "/user"], "api POST /user"),
        (["api", "--method", "POST", "/user"], "api POST /user"),
        (["api", "--field=body=value", "/user"], "api POST /user"),
        (["api", "-fbody=x", "/user"], "api POST /user"),
        (["api", "--raw-field=a=b", "/user"], "api POST /user"),
        (["api", "-X", "TRACE", "/user"], "api <?> /user"),
        (["api", "user"], "api GET user"),
        (["api", "rate_limit"], "api GET rate_limit"),
        # барьер пути: значение с пробелами — не путь, заглушка вместо утечки
        (["api", "Authorization: Bearer FAKE/TOKEN", "/user"], "api GET <?>"),
        (["run", "view", "12345", "--json", "status"], "run view"),
        (["pr", "checks", "--watch"], "pr checks"),
        (["--repo", "owner/name", "pr", "checks"], "pr checks"),
        (["auth", "token"], "auth token"),
        (["pr", "create", "--body", "SECRET"], "pr create"),
        (["myext", "SECRET123"], "myext <?>"),
        (["myext"], "myext"),
        (["pr", "view?x=1", "12345"], "pr view"),
    ]
    for args, want in cases:
        assert gh_ledger.redact_cmd(args) == want, args


def test_shim_ledger_found_but_no_python3_runs_gh_real(tmp_path, monkeypatch):
    """P2: gh-ledger в PATH, python3 нет — exec gh-real, его rc сохранён."""
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    (fakebin / "gh-ledger").write_text("#!/bin/sh\nexit 3\n")
    (fakebin / "gh-ledger").chmod(0o755)
    real = fakebin / "gh-real"
    real.write_text("#!/bin/sh\necho REAL-GH-MARK\nexit 5\n")
    real.chmod(0o755)
    shim = fakebin / "gh"
    shim.write_text((ROOT / "bin" / "gh-shim").read_text())
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(fakebin))  # python3/dirname/readlink недоступны
    for key in ("HW_GH_LEDGER_DIR", "HW_RUN_JOB_ID", "GH_REPO", "HW_GH_REAL",
                "HW_GH_LEDGER_DEPTH"):
        monkeypatch.delenv(key, raising=False)
    p = subprocess.run([str(shim), "pr", "list"], text=True, capture_output=True,
                       input="", timeout=10)
    assert p.returncode == 5  # не 3 — gh-ledger не запускался
    assert "REAL-GH-MARK" in p.stdout


def test_shim_ledger_not_executable_runs_gh_real(tmp_path, monkeypatch):
    """P2: gh-ledger найден, но не исполняем — gh работает через gh-real."""
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    (fakebin / "gh-ledger").write_text("#!/bin/sh\nexit 3\n")
    (fakebin / "gh-ledger").chmod(0o644)  # есть, но не исполняем
    real = fakebin / "gh-real"
    real.write_text("#!/bin/sh\necho REAL-GH-MARK\nexit 5\n")
    real.chmod(0o755)
    shim = fakebin / "gh"
    shim.write_text((ROOT / "bin" / "gh-shim").read_text())
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(fakebin) + ":/usr/bin:/bin")
    for key in ("HW_GH_LEDGER_DIR", "HW_RUN_JOB_ID", "GH_REPO", "HW_GH_REAL",
                "HW_GH_LEDGER_DEPTH"):
        monkeypatch.delenv(key, raising=False)
    p = subprocess.run([str(shim), "pr", "list"], text=True, capture_output=True,
                       input="", timeout=10)
    assert p.returncode == 5
    assert "REAL-GH-MARK" in p.stdout


def test_shim_without_ledger_runs_gh_real(tmp_path, monkeypatch):
    """Шим без установленного gh-ledger не ломает gh: exec прямо в gh-real."""
    bindir = tmp_path / "bindir"
    bindir.mkdir()
    real = bindir / "gh-real"
    real.write_text(FAKE_GH)
    real.chmod(0o755)
    shim = bindir / "gh"
    shim.write_text((ROOT / "bin" / "gh-shim").read_text())
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + "/usr/bin:/bin")  # gh-ledger недоступен, базовые утилиты есть
    monkeypatch.setenv("FAKE_GH_LOG", str(tmp_path / "calls.jsonl"))
    for key in ("HW_GH_LEDGER_DIR", "HW_RUN_JOB_ID", "GH_REPO", "HW_GH_REAL"):
        monkeypatch.delenv(key, raising=False)
    p = subprocess.run([str(shim), "pr", "list"], text=True, capture_output=True,
                       input="", timeout=30)
    assert p.returncode == 0
    assert p.stdout == "OUT:"
    assert "Traceback" not in p.stderr


def test_bootstrap_map_installs_gh_ledger():
    text = (ROOT / "install" / "bootstrap.sh").read_text(encoding="utf-8")
    assert '"bin/gh-ledger:$HOME/.local/bin/gh-ledger"' in text


def test_api_long_boolean_flags_keep_the_path():
    import gh_ledger as g
    assert g.redact_cmd(["api", "--paginate", "repos/o/r/pulls"]) == "api GET repos/:o/:r/pulls"
    assert g.redact_cmd(["api", "--silent", "--include", "user"]) == "api GET user"


def test_api_preview_value_is_never_written():
    import gh_ledger as g
    assert g.redact_cmd(["api", "-p", "secretpreview", "user"]) == "api GET user"
    assert g.redact_cmd(["api", "--preview", "secretpreview", "user"]) == "api GET user"


def test_api_unknown_long_flag_eats_its_value():
    import gh_ledger as g
    line = g.redact_cmd(["api", "--future-flag", "secretvalue", "user"])
    assert "secretvalue" not in line


def test_field_value_that_looks_like_repo_never_reaches_the_repo_column(env, tmp_path):
    """Круг 3 P1: значение поля -f '--repo=…' не пишется в графу repo."""
    run, records, _calls, _ledger = env
    p = run("api", "user", "-f", "--repo=FAKE/TOKEN", cwd=str(tmp_path))
    assert p.returncode == 0
    raw = json.dumps(records(), ensure_ascii=False)
    assert "FAKE" not in raw and "TOKEN" not in raw


def test_body_value_that_looks_like_repo_flag_is_not_taken(env, tmp_path):
    """Круг 3 P1: «--body --repo=o/SECRET»: слово — значение --body, не флаг."""
    run, records, _calls, _ledger = env
    p = run("issue", "create", "--body", "--repo=o/SECRETNAME", cwd=str(tmp_path))
    assert p.returncode == 0
    assert "SECRETNAME" not in json.dumps(records(), ensure_ascii=False)


def test_real_repo_flag_of_subcommand_is_still_recorded(env, tmp_path):
    run, records, _calls, _ledger = env
    run("pr", "view", "12", "-R", "owner/shopware", cwd=str(tmp_path))
    run("pr", "list", "--repo=owner/hollywool-agents", cwd=str(tmp_path))
    got = [r.get("repo") for r in records() if r.get("cmd", "").startswith("pr ")]
    assert got == ["shopware", "hollywool-agents"]


def test_malformed_repo_value_is_masked(env, tmp_path):
    run, records, _calls, _ledger = env
    run("pr", "list", "-R", "https://x.example/TOKEN?x=1", cwd=str(tmp_path))
    rec = [r for r in records() if r.get("cmd", "").startswith("pr ")][-1]
    assert rec.get("repo") == "<?>"
    assert "TOKEN" not in json.dumps(rec, ensure_ascii=False)


def _broken_launcher(tmp_path, core_text):
    """Копия лаунчера рядом с поддельным модулем журнала и gh-real."""
    root = tmp_path / "inst"
    (root / "bin").mkdir(parents=True)
    (root / "tools").mkdir()
    if core_text is not None:
        (root / "tools" / "gh_ledger.py").write_text(core_text)
    launcher = root / "bin" / "gh-ledger"
    launcher.write_text((ROOT / "bin" / "gh-ledger").read_text())
    launcher.chmod(0o755)
    real = root / "bin" / "gh-real"
    real.write_text("#!/bin/sh\necho REAL-GH-MARK \"$@\"\nexit 5\n")
    real.chmod(0o755)
    shim = root / "bin" / "gh"
    shim.write_text((ROOT / "bin" / "gh-shim").read_text())
    shim.chmod(0o755)
    return root, shim


@pytest.mark.parametrize("core_text", [None, "def broken(:\n", "raise ImportError('x')\n"])
def test_shim_with_broken_ledger_module_still_runs_gh_real(tmp_path, monkeypatch, core_text):
    """Круг 3 P2: лаунчер исполняем, а модуль пропал или не импортируется —
    gh всё равно отрабатывает через gh-real, rc и вывод сохранены."""
    root, shim = _broken_launcher(tmp_path, core_text)
    monkeypatch.setenv("PATH", str(root / "bin") + ":/usr/bin:/bin")
    for key in ("HW_GH_LEDGER_DIR", "HW_RUN_JOB_ID", "GH_REPO", "HW_GH_REAL",
                "HW_GH_LEDGER_DEPTH"):
        monkeypatch.delenv(key, raising=False)
    p = subprocess.run([str(shim), "pr", "list"], text=True, capture_output=True,
                       input="", timeout=10)
    assert p.returncode == 5
    assert "REAL-GH-MARK pr list" in p.stdout


def test_module_in_current_folder_cannot_hijack_the_ledger(env, tmp_path):
    """Подложенный json.py в текущей папке не исполняется лаунчером."""
    run, _records, _calls, _ledger = env
    work = tmp_path / "evil"
    work.mkdir()
    marker = tmp_path / "HIJACKED"
    (work / "json.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n")
    p = run("pr", "list", cwd=str(work))
    assert p.returncode == 0
    assert not marker.exists()
