"""Гейт раздачи по заявке hw-board (hooks/claim_dispatch_gate.py, инцидент 10.12).

Раунд 3 PR #796 (решение B): гейт проверяет только Agent/Task — промпт
инструмента раздачи. Раздачу через Bash-команду `hw-run task` проверяет сам
hw-run (tools/hw-run/tests/test_hw_run_claim_gate.py): хук не парсит оболочку —
кавычки вокруг флага, `cd` в другой каталог и текст после `;` в комментарии
(пункты 1–3 ревью) не его класс задач. Правило совпадения сущности — общее,
живёт в tools/hw-peers/hw_peers.py (тесты там).

Отрицательный контроль: на origin/main файла нет, тесты падают ImportError/AttributeError.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

BOARD_DB_COUNTER = [0]


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def gate():
    return _load("hooks/claim_dispatch_gate.py", "claim_dispatch_gate")


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for var in (
        "HW_RUN_JOB_ID", "HW_RUN_CONFINEMENT", "HW_HOOK_FORMAT", "ORCA_SESSION_ID",
        "HW_BOARD_SHELL", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID",
        "CODEX_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "HW_BOARD_DB",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path / "jobs"))
    return monkeypatch


def _board(tmp_path, rows, claim_rows=()):
    """rows = (id, kind, repo, branch, claims_json, status, hb_age[, owner])."""
    BOARD_DB_COUNTER[0] += 1
    db = tmp_path / f"board-{BOARD_DB_COUNTER[0]}.db"
    now = time.time()
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL, repo TEXT NOT NULL,"
        " branch TEXT NOT NULL, worktree TEXT NOT NULL, task TEXT NOT NULL, owner TEXT NOT NULL,"
        " status TEXT NOT NULL, heartbeat REAL NOT NULL, claims TEXT NOT NULL)"
    )
    conn.execute("CREATE TABLE claims (entity TEXT PRIMARY KEY, owner TEXT NOT NULL)")
    for row in rows:
        rid, kind, repo, branch, claims, status, age = row[:7]
        owner = row[7] if len(row) > 7 else rid
        conn.execute(
            "INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rid, kind, repo, branch, repo, "", owner, status, now - age, json.dumps(claims)),
        )
    for entity, owner in claim_rows:
        conn.execute("INSERT INTO claims VALUES (?,?)", (entity, owner))
    conn.commit()
    conn.close()
    return db


def _incident_board(tmp_path, with_own_claim=False):
    rows = [
        ("claude:me", "claude-session", "/t/hollywool-agents", "feat/x", ["shopware:v109-gate"] if with_own_claim else [], "running", 5),
        ("claude:other", "claude-session", "/t/.shopware-repository", "claude/kits-tryon-artifacts", ["shopware:kits"], "running", 5),
        ("claude:stale", "claude-session", "/t/.shopware-repository", "claude/old", ["shopware:old"], "running", 5000),
    ]
    claims = [("shopware:kits", "claude:other"), ("shopware:old", "claude:stale")]
    if with_own_claim:
        claims.append(("shopware:v109-gate", "claude:me"))
    return _board(tmp_path, rows, claims)


def _run(gate, payload, capsys):
    sys.stdin = io.StringIO(json.dumps(payload))
    rc = gate.main()
    out = capsys.readouterr()
    return rc, out.out, out.err


AGENT_DISPATCH = {
    "hook_event_name": "PreToolUse",
    "tool_name": "Agent",
    "session_id": "me",
    "cwd": "/t/hollywool-agents",
    "tool_input": {
        "subagent_type": "general-purpose",
        "prompt": "Подбери наборы по цвету в Shopware: kits, ветки claude/kits-*",
    },
}


def test_codex_spawn_agent_nested_message_is_denied(gate, clean_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    payload = {"tool_name": "spawn_agent", "session_id": "me",
               "tool_input": {"nested": [{"message": "shopware:kits"}]}}
    rc, out, err = _run(gate, payload, capsys)
    assert rc == 0 and not err
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_codex_send_message_is_denied(gate, clean_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    rc, out, err = _run(gate, {"tool_name": "send_message", "session_id": "me",
                               "tool_input": {"message": "shopware:kits"}}, capsys)
    assert rc == 0 and not err
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_codex_followup_task_is_denied(gate, clean_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    rc, out, err = _run(gate, {"tool_name": "followup_task", "session_id": "me",
                               "tool_input": {"message": "shopware:kits"}}, capsys)
    assert rc == 0 and not err
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_observed_claim_does_not_override_exclusive_owner(gate, clean_env, monkeypatch, tmp_path, capsys):
    board = _board(tmp_path, [
        ("claude:a", "claude-session", "/a", "main", [], "running", 1),
        ("claude:b", "claude-session", "/b", "main", ["shopware:kits"], "running", 1),
    ], [("shopware:kits", "claude:a")])
    monkeypatch.setenv("HW_BOARD_DB", str(board))
    payload = dict(AGENT_DISPATCH, session_id="a", tool_input={"prompt": "shopware:kits"})
    rc, out, err = _run(gate, payload, capsys)
    assert rc == 0 and out == "" and not err
    payload["session_id"] = "c"
    rc, out, err = _run(gate, payload, capsys)
    assert rc == 0 and "claude:a" in json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_bad_board_path_fails_open_with_warning(gate, clean_env, monkeypatch, tmp_path, capsys, kind):
    path = tmp_path / "board"
    if kind == "symlink":
        path.symlink_to(tmp_path / "missing")
    else:
        path.mkdir()
    monkeypatch.setenv("HW_BOARD_DB", str(path))
    rc, out, err = _run(gate, AGENT_DISPATCH, capsys)
    assert rc == 0 and out == "" and "claim_dispatch_gate" in err


def test_broken_observation_does_not_disable_exclusive_gate(gate, clean_env, monkeypatch, tmp_path, capsys):
    db = _incident_board(tmp_path)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE entries SET claims='null' WHERE id='claude:stale'")
        conn.execute("UPDATE entries SET claims='null' WHERE id='claude:me'")
    monkeypatch.setenv("HW_BOARD_DB", str(db))
    rc, out, err = _run(gate, AGENT_DISPATCH, capsys)
    assert rc == 0
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "board" in err


@pytest.mark.parametrize("corrupt", ["utf8", "deep"])
def test_corrupt_observations_do_not_disable_exclusive_claims(gate, clean_env, monkeypatch, tmp_path, capsys, corrupt):
    db = _incident_board(tmp_path)
    with sqlite3.connect(db) as conn:
        if corrupt == "utf8":
            conn.execute("UPDATE entries SET claims=CAST(x'80' AS TEXT) WHERE id='claude:me'")
        else:
            conn.execute("UPDATE entries SET claims=? WHERE id='claude:me'", ("[" * 2000 + "]" * 2000,))
    monkeypatch.setenv("HW_BOARD_DB", str(db))
    rc, out, err = _run(gate, AGENT_DISPATCH, capsys)
    assert rc == 0 and "board" in err
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_corrupt_finished_heartbeat_does_not_disable_gate(gate, clean_env, monkeypatch, tmp_path, capsys):
    db = _incident_board(tmp_path)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE entries SET status='done', heartbeat='invalid' WHERE id='claude:stale'")
    monkeypatch.setenv("HW_BOARD_DB", str(db))
    rc, out, err = _run(gate, AGENT_DISPATCH, capsys)
    assert rc == 0 and not err
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_incident_agent_dispatch_about_kits_is_denied(gate, clean_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    rc, out, err = _run(gate, AGENT_DISPATCH, capsys)
    assert rc == 0
    decision = json.loads(out)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    reason = decision["permissionDecisionReason"]
    assert "сущность shopware:kits ведёт claude:other" in reason
    assert "hw-peers send --kind handoff" in reason and "hw-board handoff" in reason
    assert not err


def test_pair_control_own_claim_and_unrelated_dispatch_pass(gate, clean_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path, with_own_claim=True)))
    # своя заявка shopware:v109-gate: раздача про v109 gate в Shopware — пропуск
    own = dict(AGENT_DISPATCH, tool_input={"prompt": "Проверь v109 gate в Shopware"})
    rc, out, err = _run(gate, own, capsys)
    assert rc == 0 and out == "" and not err
    # раздача без упоминаний чужих заявок — пропуск
    other = dict(AGENT_DISPATCH, tool_input={"prompt": "Сделай отчёт по складу"})
    rc, out, err = _run(gate, other, capsys)
    assert rc == 0 and out == "" and not err


def test_bash_hw_run_task_is_not_gated_by_the_hook(gate, clean_env, monkeypatch, tmp_path, capsys):
    """Раунд 3, решения A–B: Bash-ветки в гейте нет — `hw-run task` проверяет сам
    hw-run после чтения промпта/брифа. Хук не парсит оболочку, поэтому кавычки
    вокруг флага (п.1), `cd` в другой каталог (п.2) и текст после `;` в
    комментарии (п.3) не дают ни ложного отказа, ни молчаливого пропуска здесь —
    их класс закрыт в hw-run структурно."""
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    hw_run = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "session_id": "me",
        "tool_input": {"command": "hw-run task --agent claude-2 'Разбери kits в shopware'"},
    }
    rc, out, err = _run(gate, hw_run, capsys)
    assert rc == 0 and out == "" and not err
    # п.3: текст после `;` в комментарии — не команда, ложного отказа нет
    comment = dict(hw_run, tool_input={"command": "echo ok # ; hw-run task shopware:kits"})
    rc, out, err = _run(gate, comment, capsys)
    assert rc == 0 and out == "" and not err
    # п.1: флаг в кавычках — тоже просто Bash-команда, гейт молчит (бриф проверит hw-run)
    quoted = dict(hw_run, tool_input={"command": 'hw-run task "--prompt-file" ./brief.md'})
    rc, out, err = _run(gate, quoted, capsys)
    assert rc == 0 and out == "" and not err
    # запуск через python и Codex-форма exec_command/cmd — тоже без гейта
    via_py = dict(hw_run, tool_input={"command": "python3 tools/hw-run/hw_run.py task --agent a 'kits в shopware'"})
    rc, out, err = _run(gate, via_py, capsys)
    assert rc == 0 and out == "" and not err
    codex = {"hook_event_name": "PreToolUse", "tool_name": "exec_command", "session_id": "me",
             "tool_input": {"cmd": "hw-run task --agent a 'kits в shopware'"}}
    rc, out, err = _run(gate, codex, capsys)
    assert rc == 0 and out == "" and not err
    # обычный Bash с упоминанием hw-run в данных — не раздача, молчим
    plain = dict(hw_run, tool_input={"command": "echo 'kits' && echo 'hw-run task'"})
    rc, out, err = _run(gate, plain, capsys)
    assert rc == 0 and out == "" and not err


def test_multibyte_oversized_stdin_fails_open_with_warning(gate, clean_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    payload = dict(AGENT_DISPATCH, tool_input={"prompt": "shopware:kits " + "я" * 33000})
    sys.stdin = io.StringIO(json.dumps(payload, ensure_ascii=False))
    rc = gate.main()
    captured = capsys.readouterr()
    assert rc == 0 and captured.out == "" and "65536" in captured.err


def test_oversized_stdin_and_broken_json_skip_with_stderr(gate, clean_env, monkeypatch, tmp_path, capsys):
    """Раунд 3, п.7: вход длиннее 65536 байт или битый JSON — пропуск СО строкой
    в stderr, не молчаливый."""
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    sys.stdin = io.StringIO("x" * 65537)
    assert gate.main() == 0
    out = capsys.readouterr()
    assert out.out == ""
    assert "claim_dispatch_gate" in out.err and out.err.count("\n") <= 1
    sys.stdin = io.StringIO("not json{")
    assert gate.main() == 0
    out = capsys.readouterr()
    assert out.out == ""
    assert "claim_dispatch_gate" in out.err and out.err.count("\n") <= 1
    # не-словарный JSON — тоже пропуск со строкой
    sys.stdin = io.StringIO('[1, 2, 3]')
    assert gate.main() == 0
    out = capsys.readouterr()
    assert out.out == ""
    assert "claim_dispatch_gate" in out.err and out.err.count("\n") <= 1


def test_worker_sandbox_and_no_claims_are_noop(gate, clean_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HW_RUN_JOB_ID", "job-1")
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    rc, out, err = _run(gate, AGENT_DISPATCH, capsys)
    assert rc == 0 and out == "" and not err
    monkeypatch.delenv("HW_RUN_JOB_ID")
    # нет заявок — молчим
    monkeypatch.setenv("HW_BOARD_DB", str(_board(tmp_path, [("claude:me", "claude-session", "/t/r", "main", [], "running", 5)])))
    rc, out, err = _run(gate, AGENT_DISPATCH, capsys)
    assert rc == 0 and out == "" and not err
    # протухшая заявка не считается живой
    monkeypatch.setenv("HW_BOARD_DB", str(_board(
        tmp_path, [("claude:other", "claude-session", "/t/r", "main", ["shopware:kits"], "running", 5000)],
        [("shopware:kits", "claude:other")],
    )))
    rc, out, err = _run(gate, AGENT_DISPATCH, capsys)
    assert rc == 0 and out == "" and not err


def test_hook_failure_is_fail_open_with_stderr_line(gate, clean_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))

    def boom(_self_key=""):
        raise RuntimeError("board read timeout")

    monkeypatch.setattr(gate.hw_peers, "live_board_claims", boom)
    rc, out, err = _run(gate, AGENT_DISPATCH, capsys)
    assert rc == 0 and out == ""
    assert "claim_dispatch_gate" in err and err.count("\n") <= 1


def test_agy_forms_deny_and_allow(gate, clean_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    monkeypatch.setenv("HW_HOOK_FORMAT", "antigravity")
    # AGY run_command с hw-run task — больше не гейтится (решение B): проверяет сам hw-run
    agy_shell = {
        "toolCall": {"name": "run_command", "args": {"CommandLine": "hw-run task --agent a 'kits в shopware'"}},
        "conversationId": "conv-1",
    }
    rc, out, err = _run(gate, agy_shell, capsys)
    assert rc == 0 and json.loads(out) == {"decision": "allow"}
    # AGY-инструмент раздачи по имени
    agy_agent = {"toolCall": {"name": "agent", "args": {"prompt": "разбери Shopware kits"}}, "conversationId": "conv-1"}
    rc, out, err = _run(gate, agy_agent, capsys)
    assert rc == 0 and json.loads(out)["decision"] == "deny"
    # раздача Agent без упоминаний чужих заявок — молчаливый пропуск
    agy_clean_agent = {"toolCall": {"name": "agent", "args": {"prompt": "сделай отчёт по складу"}}, "conversationId": "conv-1"}
    rc, out, err = _run(gate, agy_clean_agent, capsys)
    assert rc == 0 and json.loads(out) == {"decision": "allow"}
    # своя заявка (agy:conv-1) — пропуск
    monkeypatch.setenv("HW_BOARD_DB", str(_board(
        tmp_path,
        [
            ("agy:conv-1", "agy-session", "/t/r", "main", ["shopware:kits"], "running", 5),
            ("claude:other", "claude-session", "/t/r", "main", [], "running", 5),
        ],
        [("shopware:kits", "agy:conv-1")],
    )))
    rc, out, err = _run(gate, agy_agent, capsys)
    assert rc == 0 and json.loads(out) == {"decision": "allow"}


def test_broken_install_hw_peers_missing_is_fail_open(gate, clean_env, monkeypatch, tmp_path, capsys):
    """Сломанная установка (нет tools/hw-peers рядом с хуком): пропуск со строкой
    в stderr, не трейсбек (контракт orchestration/tests/test_hooks_contract.py)."""
    monkeypatch.setattr(gate, "hw_peers", None)
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    rc, out, err = _run(gate, AGENT_DISPATCH, capsys)
    assert rc == 0 and out == ""
    assert "claim_dispatch_gate" in err and "Traceback" not in err
    # AGY при этом получает валидный JSON
    monkeypatch.setenv("HW_HOOK_FORMAT", "antigravity")
    rc, out, err = _run(gate, {"toolCall": {"name": "agent", "args": {"prompt": "kits"}}}, capsys)
    assert rc == 0 and json.loads(out) == {"decision": "allow"}


def test_handoff_claim_follows_owner_both_directions(gate, clean_env, monkeypatch, tmp_path, capsys):
    """Ревью PR #796, п.2: держатель — текущий entries.owner после hw-board handoff
    (id записи не меняется). Прежний владелец получает отказ, получатель — пропуск."""
    # handoff claude:a → claude:b: id остался claude:a, владелец теперь claude:b
    board = _board(
        tmp_path,
        [("claude:a", "claude-session", "/t/r", "claude/kits", [], "running", 5, "claude:b")],
        [("shopware:kits", "claude:a")],
    )
    monkeypatch.setenv("HW_BOARD_DB", str(board))
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "tool_input": {"prompt": "Shopware kits colour picker"},
    }
    # прежний владелец claude:a: заявка уже не его — раздача отклоняется
    rc, out, err = _run(gate, dict(payload, session_id="a"), capsys)
    assert rc == 0
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "сущность shopware:kits ведёт claude:b" in json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
    # получатель claude:b: заявка его — пропуск
    rc, out, err = _run(gate, dict(payload, session_id="b"), capsys)
    assert rc == 0 and out == "" and not err
    # третья сессия — по-прежнему отказ
    rc, out, err = _run(gate, dict(payload, session_id="c"), capsys)
    assert rc == 0 and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_common_word_claim_does_not_block_unrelated_dispatch(gate, clean_env, monkeypatch, tmp_path, capsys):
    """Ревью PR #796, п.3: живая заявка shopware:main не запрещает «check the main menu»."""
    board = _board(
        tmp_path,
        [("claude:other", "claude-session", "/t/r", "main", ["shopware:main"], "running", 5)],
        [("shopware:main", "claude:other")],
    )
    monkeypatch.setenv("HW_BOARD_DB", str(board))
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "session_id": "me",
        "tool_input": {"prompt": "check the main menu"},
    }
    rc, out, err = _run(gate, payload, capsys)
    assert rc == 0 and out == "" and not err
    # а явное упоминание полной сущности — блокируется
    full = dict(payload, tool_input={"prompt": "проверь заявку shopware:main"})
    rc, out, err = _run(gate, full, capsys)
    assert rc == 0 and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_board_read_error_fails_open_with_stderr(gate, clean_env, monkeypatch, tmp_path, capsys):
    """Ревью PR #796, п.6: ошибка SQLite (битый файл, блокировка) — не пустой список
    молча: гейт уходит в fail-open со строкой в stderr."""
    bad = tmp_path / "board.db"
    bad.write_bytes(b"not a sqlite database at all" * 10)
    monkeypatch.setenv("HW_BOARD_DB", str(bad))
    rc, out, err = _run(gate, AGENT_DISPATCH, capsys)
    assert rc == 0 and out == ""
    assert "claim_dispatch_gate" in err and err.count("\n") <= 1


@pytest.mark.parametrize("name", ["invoke_subagent", "swarm", "run_workflow", "send_message", "define_subagent"])
def test_agy_real_dispatch_tools_are_denied(gate, clean_env, monkeypatch, tmp_path, capsys, name):
    """Ревью #796 (Gemini): у AGY раздача идёт через invoke_subagent (журналы agy 1.5.28)."""
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    monkeypatch.setenv("HW_HOOK_FORMAT", "antigravity")
    payload = {"toolCall": {"name": name, "args": {"Prompt": "разбери Shopware kits"}}, "conversationId": "conv-1"}
    rc, out, err = _run(gate, payload, capsys)
    assert rc == 0 and json.loads(out)["decision"] == "deny"


@pytest.mark.parametrize("name", ["SendMessage", "Workflow"])
def test_claude_send_message_and_workflow_are_denied(gate, clean_env, monkeypatch, tmp_path, capsys, name):
    """Ревью #796 (Gemini): SendMessage досылает чужую задачу уже запущенному субагенту."""
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    payload = {**AGENT_DISPATCH, "tool_name": name, "tool_input": {"to": "w1", "message": "shopware:kits"}}
    rc, out, err = _run(gate, payload, capsys)
    assert rc == 0 and not err
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_installed_claude_matcher_covers_every_dispatch_tool(gate):
    installer = _load("install/wire_claim_gate.py", "wire_claim_gate_matcher")
    matched = {t.lower() for t in installer.CLAUDE_MATCHER.split("|")}
    assert matched == set(gate.DISPATCH_TOOLS["claude"])
