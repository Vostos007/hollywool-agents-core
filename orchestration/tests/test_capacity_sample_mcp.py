"""Поле mcp снимка нагрузки: MCP-помощники по поддельному /proc во временной папке.

Помощник — слово «mcp» в имени файла одного из первых 6 аргументов или аргумент
ровно mcp/--mcp; обёртка с ребёнком (npx → node) — один помощник; владелец — comm
первого предка из списка, родитель pid 1 — «orphan». В замер идут только числа.
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))

import capacity_sample as cs

NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)


def _fake_proc(root: Path, procs: dict[int, dict]) -> Path:
    """Поддельный /proc: argv → cmdline, comm+ppid → stat, rss/swap → status (RssAnon, VmSwap).

    Спецключи status/stat задают файл целиком — для нечитаемых и неполных случаев.
    """
    proc = root / "proc"
    for pid, spec in procs.items():
        entry = proc / str(pid)
        entry.mkdir(parents=True)
        if spec.get("argv") is not None:
            (entry / "cmdline").write_bytes(b"\0".join(a.encode() for a in spec["argv"]) + b"\0")
        if spec.get("stat") is not None:
            (entry / "stat").write_text(spec["stat"], encoding="utf-8")
        elif spec.get("comm") is not None:
            (entry / "stat").write_text(f"{pid} ({spec['comm']}) S {spec.get('ppid', 1)} {pid} {pid} 0 - 1 0 0\n",
                                        encoding="utf-8")
        if spec.get("status") is not None:
            (entry / "status").write_text(spec["status"], encoding="utf-8")
        elif spec.get("rss") is not None:
            (entry / "status").write_text(f"Name:\t{spec.get('comm', 'proc')}\nVmRSS:\t9 kB\n"
                                          f"RssAnon:\t{spec['rss']} kB\nVmSwap:\t{spec.get('swap', 0)} kB\n",
                                          encoding="utf-8")
    return proc


def test_helpers_word_forms_wrapper_child_and_owners(tmp_path):
    """Обёртка npx с ребёнком node — один помощник; формы слова mcp; mcpherson не считается."""
    proc = _fake_proc(tmp_path, {
        1: {"argv": ["/sbin/init"], "comm": "systemd", "ppid": 0},
        5: {"argv": ["claude"], "comm": "claude", "ppid": 1},
        6: {"argv": ["codex"], "comm": "codex", "ppid": 1},
        # обёртка и её ребёнок: считаются одним помощником claude, память суммируется
        100: {"argv": ["npx", "-y", "gbrain-mcp"], "comm": "npx", "ppid": 5, "rss": 100, "swap": 10},
        101: {"argv": ["node", "/app/node_modules/.bin/mcp-server-github"], "comm": "node", "ppid": 100,
              "rss": 200, "swap": 0},
        102: {"argv": ["python3", "/opt/mcp_server.py"], "comm": "python3", "ppid": 6, "rss": 50, "swap": 20},
        103: {"argv": ["codegraph", "serve", "--mcp"], "comm": "codegraph", "ppid": 6, "rss": 30, "swap": 0},
        104: {"argv": ["node", "mcpherson.js"], "comm": "node", "ppid": 6, "rss": 999, "swap": 999},
        105: {"argv": ["some-mcpthing", "run"], "comm": "node", "ppid": 6},
        106: {"argv": ["run-tool", "mcp"], "comm": "node", "ppid": 5, "rss": 5, "swap": 0},
        107: {"argv": ["node", "MCP_Tool.py"], "comm": "node", "ppid": 6, "rss": 7, "swap": 0},
        108: {"argv": ["node", "context7-mcp"], "comm": "node", "ppid": 5, "rss": 8, "swap": 0},
    })
    # помощники: 100 с ребёнком 101 (один), 102, 103, 106, 107, 108; 104 и 105 — нет
    assert cs._mcp(proc) == {"count": 6, "rss_anon_kib": 400, "swap_kib": 30,
                             "by_owner": {"claude": 3, "codex": 3}}


def test_client_with_mcp_config_is_owner_not_helper(tmp_path):
    """claude --mcp-config … — владелец двух помощников, а не обёртка; comm — номер версии."""
    proc = _fake_proc(tmp_path, {
        5: {"argv": ["/opt/claude", "--strict-mcp-config", "--mcp-config", "/tmp/mcp.json"], "comm": "2.1.358",
            "ppid": 1, "rss": 500, "swap": 1},
        6: {"argv": ["node", "run.js", "--mcp-config", "/tmp/mcp.json"], "comm": "node", "ppid": 1, "rss": 40},
        10: {"argv": ["node", "context7-mcp"], "comm": "node", "ppid": 5, "rss": 100, "swap": 1},
        11: {"argv": ["python3", "mcp_server.py"], "comm": "python3", "ppid": 5, "rss": 150, "swap": 1},
    })
    assert cs._mcp(proc) == {"count": 2, "rss_anon_kib": 250, "swap_kib": 2, "by_owner": {"claude": 2}}


def test_wrapper_with_shell_between_is_one_helper(tmp_path):
    """npx → sh → node — один помощник; клиент внутри помощника начинает новую цепочку."""
    proc = _fake_proc(tmp_path, {
        5: {"argv": ["claude"], "comm": "claude", "ppid": 1},
        10: {"argv": ["npx", "-y", "@playwright/mcp@latest", "--headless"], "comm": "npx", "ppid": 5, "rss": 10},
        11: {"argv": ["sh", "-c", "playwright-mcp --headless"], "comm": "sh", "ppid": 10, "rss": 1},
        12: {"argv": ["node", "/app/.bin/playwright-mcp", "--headless"], "comm": "node", "ppid": 11, "rss": 100},
        13: {"argv": ["codex"], "comm": "codex", "ppid": 12},
        14: {"argv": ["gbrain-mcp"], "comm": "gbrain-mcp", "ppid": 13, "rss": 1000},
    })
    assert cs._mcp(proc) == {"count": 2, "rss_anon_kib": 1110, "swap_kib": 0,
                             "by_owner": {"claude": 1, "codex": 1}}


def test_orphan_and_missing_owner(tmp_path):
    """Родитель pid 1 — «orphan»; предка из списка нет — «other»; цепочка через sh находит pi."""
    proc = _fake_proc(tmp_path, {
        1: {"argv": ["systemd"], "comm": "systemd", "ppid": 0},
        200: {"argv": ["gbrain-mcp"], "comm": "node", "ppid": 1, "rss": 10, "swap": 0},
        201: {"argv": ["mcp"], "comm": "mcp", "ppid": 202, "rss": 5, "swap": 0},
        202: {"argv": ["bash"], "comm": "bash", "ppid": 203},
        203: {"argv": ["weird"], "comm": "weird", "ppid": 1},
        210: {"argv": ["x-mcp"], "comm": "node", "ppid": 211, "rss": 4, "swap": 0},
        211: {"argv": ["sh"], "comm": "sh", "ppid": 212},
        212: {"argv": ["pi"], "comm": "pi", "ppid": 1},
    })
    assert cs._mcp(proc) == {"count": 3, "rss_anon_kib": 19, "swap_kib": 0,
                             "by_owner": {"orphan": 1, "other": 1, "pi": 1}}


def test_unreadable_processes_are_skipped(tmp_path):
    """Исчез (нет stat), без status, status без RssAnon — процесс пропускается целиком."""
    proc = _fake_proc(tmp_path, {
        1: {"argv": ["systemd"], "comm": "systemd", "ppid": 0},
        300: {"argv": ["gbrain-mcp"], "comm": "node", "ppid": 1, "rss": 100, "swap": 10},
    })
    # 301: cmdline есть, stat нет — процесс исчез между чтениями
    (proc / "301").mkdir()
    (proc / "301" / "cmdline").write_bytes(b"node\0mcp-server\0")
    # 302: cmdline и stat есть, status нет — память неизвестна
    (proc / "302").mkdir()
    (proc / "302" / "cmdline").write_bytes(b"node\0mcp-server\0")
    (proc / "302" / "stat").write_text("302 (node) S 1 302 302 0 - 1 0 0\n", encoding="utf-8")
    # 303: status без RssAnon (как у процесса ядра) — нечитаем, не помощник
    (proc / "303").mkdir()
    (proc / "303" / "cmdline").write_bytes(b"node\0mcp-server\0")
    (proc / "303" / "stat").write_text("303 (node) S 1 303 303 0 - 1 0 0\n", encoding="utf-8")
    (proc / "303" / "status").write_text("Name:\tnode\nVmSwap:\t5 kB\n", encoding="utf-8")
    assert cs._mcp(proc) == {"count": 1, "rss_anon_kib": 100, "swap_kib": 10, "by_owner": {"orphan": 1}}


def test_proc_root_missing_or_empty(tmp_path):
    """/proc целиком не читается — None; пустой и без процессов — нули, не ошибка."""
    assert cs._mcp(tmp_path / "nope") is None
    empty = tmp_path / "proc"
    empty.mkdir()
    assert cs._mcp(empty) == {"count": 0, "rss_anon_kib": 0, "swap_kib": 0, "by_owner": {}}
    (empty / "meminfo").write_text("MemAvailable: 1 kB\n", encoding="utf-8")  # не числовой каталог
    assert cs._mcp(empty)["count"] == 0


def test_take_sample_adds_mcp_field(tmp_path):
    """Поле mcp в снимке рядом с остальными; аргументы процессов в замер не попадают."""
    proc = _fake_proc(tmp_path, {
        1: {"argv": ["systemd"], "comm": "systemd", "ppid": 0},
        5: {"argv": ["claude"], "comm": "claude", "ppid": 1},
        100: {"argv": ["npx", "-y", "gbrain-mcp"], "comm": "npx", "ppid": 5, "rss": 42, "swap": 1},
        104: {"argv": ["node", "mcpherson.js"], "comm": "node", "ppid": 5, "rss": 999, "swap": 999},
    })
    sample = cs.take_sample(proc=proc, cgroup_root=tmp_path / "cg", jobs_root=tmp_path / "jobs",
                            permit_script=tmp_path / "nope.py", now=NOW, nproc=4)
    assert sample["mcp"] == {"count": 1, "rss_anon_kib": 42, "swap_kib": 1, "by_owner": {"claude": 1}}
    text = json.dumps(sample, ensure_ascii=False)
    assert "gbrain-mcp" not in text and "mcpherson" not in text and "npx" not in text
    assert sample["schema"] == 3 and sample["ts_utc"] == "2026-11-30T10:00:00Z"  # прежние поля не тронуты
    assert sample["hw_run"]["jobs_running"] == 0 and sample["mem"]["available_kib"] is None
