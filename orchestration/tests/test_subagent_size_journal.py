"""Журнал замера длинных ответов субагентов (наряд tokens-agents-1010, М8).

Пары плана: нарушитель (больше ~2 КБ или больше 10 строк) записан одной
строкой {ts, agent, agent_id, bytes, lines, session}; ответ в лимите не
записан. Хук никогда не блокирует и не пишет в контекст; сбой записи
(каталог состояния — файл) ход не ломает. Маркер сессии — HW_SESSION_ID
лаунчера координатора, без него — session_id payload.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "hooks" / "subagent_size_journal.py"


def run(payload, env_extra, raw=None):
    env = {k: v for k, v in os.environ.items()
           if k not in {"HW_STATE_DIR", "HW_SESSION_ID"}}
    env.update(env_extra)
    r = subprocess.run([sys.executable, str(HOOK)],
                       input=raw if raw is not None else json.dumps(payload),
                       capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0 and r.stdout == "", (r.returncode, r.stdout, r.stderr[-200:])
    assert "Traceback" not in r.stderr, r.stderr[-300:]
    return r


def agent_payload(content, agent="general-purpose", agent_id="agent-1"):
    return {"hook_event_name": "PostToolUse", "session_id": "sess-1",
            "tool_name": "Agent", "tool_input": {"subagent_type": agent,
                                                 "prompt": "задача"},
            "tool_response": {"content": content},
            "agent_id": agent_id}


def rows(state: Path):
    journal = state / "measure" / "subagent_sizes.jsonl"
    if not journal.exists():
        return []
    return [json.loads(line) for line in
            journal.read_text(encoding="utf-8").splitlines()]


def test_oversized_response_recorded(tmp_path):
    """(+) нарушитель: 11 строк (>10) — записан, поля целы, JSON строки цел."""
    state = tmp_path / "st"
    content = "\n".join(f"строка {i}" for i in range(11))
    run(agent_payload(content), {"HW_STATE_DIR": str(state),
                                 "HW_SESSION_ID": "coord-20261010T000000Z-1"})
    written = rows(state)
    assert len(written) == 1
    row = written[0]
    assert row["agent"] == "general-purpose"
    assert row["agent_id"] == "agent-1"
    assert row["lines"] == 11
    assert row["bytes"] > 0
    assert row["session"] == "coord-20261010T000000Z-1"
    assert "ts" in row


def test_big_but_few_lines_recorded(tmp_path):
    """(+) нарушитель по размеру: 3000 байт в одной строке — записан."""
    state = tmp_path / "st"
    run(agent_payload("x" * 3000), {"HW_STATE_DIR": str(state)})
    assert len(rows(state)) == 1


def test_within_limit_not_recorded(tmp_path):
    """(−) ответ в лимите (мало строк и мало байт) — журнал не растёт."""
    state = tmp_path / "st"
    run(agent_payload("готово"), {"HW_STATE_DIR": str(state)})
    run(agent_payload("строка\n" * 5), {"HW_STATE_DIR": str(state)})
    assert rows(state) == []


def test_lines_exactly_ten_not_recorded(tmp_path):
    """(−) ровно 10 строк — в лимите, не записан; 11 — записан."""
    state = tmp_path / "st"
    run(agent_payload("строка\n" * 10), {"HW_STATE_DIR": str(state)})
    assert rows(state) == []
    run(agent_payload("строка\n" * 11), {"HW_STATE_DIR": str(state)})
    assert len(rows(state)) == 1


def test_session_marker_falls_back_to_payload(tmp_path):
    """(−) без HW_SESSION_ID лаунчера строка помечается session_id payload."""
    state = tmp_path / "st"
    run(agent_payload("x" * 3000), {"HW_STATE_DIR": str(state)})
    assert rows(state)[0]["session"] == "sess-1"


def test_write_failure_does_not_break_turn(tmp_path):
    """(−) сбой записи (каталог состояния — файл) — rc 0, пусто, ход цел."""
    broken = tmp_path / "st"
    broken.write_text("не каталог", encoding="utf-8")
    run(agent_payload("x" * 3000), {"HW_STATE_DIR": str(broken)})


def test_broken_input_is_silent(tmp_path):
    """(−) неразобранный вход — rc 0, пусто, без трейсбека."""
    run({}, {"HW_STATE_DIR": str(tmp_path / "st")}, raw="это не json {{{")
    assert rows(tmp_path / "st") == []


def test_other_tools_ignored(tmp_path):
    """(−) PostToolUse не Agent (Bash/Read) журналом не разбирается."""
    state = tmp_path / "st"
    payload = {"hook_event_name": "PostToolUse", "session_id": "s",
               "tool_name": "Bash", "tool_input": {"command": "ls"},
               "tool_response": {"content": "x" * 5000}}
    run(payload, {"HW_STATE_DIR": str(state)})
    assert rows(state) == []
