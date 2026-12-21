"""hw-run task не стартует по чужой живой заявке hw-board (инцидент 10.12, раунд 3 PR #796).

Решение A: проверку чужой заявки для `hw-run task` перенёс сам hw-run — после
чтения промпта/брифа (тот же read_prompt_file, та же рабочая папка) и до
резерва слота/запуска. Гейт PreToolUse больше не разбирает Bash-команды
(пункты 1–3 ревью: кавычки вокруг флага, `cd` в другой каталог, текст после `;`
в комментарии): argv парсит argparse, бриф читает hw-run из своей папки.
Правило совпадения сущности и чтение живых заявок — общие с гейтом Agent/Task
(tools/hw-peers/hw_peers.py).

Отрицательные контроли: собственная заявка и отсутствие заявок — задание
стартует; ошибка чтения доски — fail-open со строкой в stderr, не отказ.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
from test_hw_run import plain_env  # noqa: E401  (fixture)

SESSION_VARS = ("CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID",
                "CODEX_SESSION_ID", "ORCA_AGENT_SESSION_ID", "HW_RUN_OWNER")


def _board(tmp_path, rows, claim_rows=()):
    """hw-board DB с реальной схемой; rows = (id, owner, claims_json)."""
    db = tmp_path / "board.db"
    now = time.time()
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL, repo TEXT NOT NULL,"
        " branch TEXT NOT NULL, worktree TEXT NOT NULL, task TEXT NOT NULL, owner TEXT NOT NULL,"
        " status TEXT NOT NULL, heartbeat REAL NOT NULL, claims TEXT NOT NULL)"
    )
    conn.execute("CREATE TABLE claims (entity TEXT PRIMARY KEY, owner TEXT NOT NULL)")
    for rid, owner, claims in rows:
        conn.execute(
            "INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?)",
            (rid, "claude-session", "/t/r", "main", "/t/r", "", owner, "running", now - 5, json.dumps(claims)),
        )
    for entity, owner in claim_rows:
        conn.execute("INSERT INTO claims VALUES (?,?)", (entity, owner))
    conn.commit()
    conn.close()
    return db


@pytest.fixture
def no_session_env(monkeypatch):
    for name in SESSION_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def stub_launch(monkeypatch):
    """Ни один запуск не должен случиться: run_task/plan_task подменены."""
    launched = []

    def fake(*a, **kw):
        launched.append(a[1] if len(a) > 1 else kw.get("prompt"))
        return {"status": "ok"}

    monkeypatch.setattr(hw_run, "run_task", fake)
    monkeypatch.setattr(hw_run, "plan_task", fake)
    return launched


def _incident_board(tmp_path):
    """Живая заявка shopware:kits у claude:other (инцидент 10.12)."""
    return _board(
        tmp_path,
        [("claude:other", "claude:other", ["shopware:kits"])],
        [("shopware:kits", "claude:other")],
    )


def test_task_prompt_with_foreign_live_claim_is_refused(
    plain_env, no_session_env, monkeypatch, tmp_path, capsys, stub_launch
):
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "me")
    rc = hw_run.main(["task", "--agent", "glm-pi", "Shopware kits colour picker"])
    assert rc == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "refused"
    assert "сущность shopware:kits ведёт claude:other" in out["reason"]
    assert "hw-peers send --kind handoff" in out["reason"] and "hw-board handoff" in out["reason"]
    assert not stub_launch


def test_task_brief_is_checked_from_process_cwd(
    plain_env, no_session_env, monkeypatch, tmp_path, capsys, stub_launch
):
    """П.2: `cd /другой && hw-run task --prompt-file brief.md` — бриф читается из
    рабочей папки самого hw-run, тем же кодом, что отдаёт его заданию."""
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "me")
    workdir = tmp_path / "другой-каталог"
    workdir.mkdir()
    (workdir / "brief.md").write_text("Shopware kits colour picker: подбери наборы", encoding="utf-8")
    monkeypatch.chdir(workdir)
    # п.1: кавычки вокруг флага в shell-строке снимает оболочка — hw-run видит argv
    rc = hw_run.main(["task", "--agent", "glm-pi", "--prompt-file", "brief.md"])
    assert rc == 2
    out = json.loads(capsys.readouterr().out)
    assert "сущность shopware:kits ведёт claude:other" in out["reason"]
    assert not stub_launch
    # форма --prompt-file=… — тот же бриф
    rc = hw_run.main(["task", "--agent", "glm-pi", f"--prompt-file={workdir / 'brief.md'}"])
    assert rc == 2
    assert "сущность shopware:kits ведёт claude:other" in json.loads(capsys.readouterr().out)["reason"]


def test_task_plan_only_is_refused_too(
    plain_env, no_session_env, monkeypatch, tmp_path, capsys, stub_launch
):
    """План чужой работы тоже не строится: проверка до plan_task."""
    monkeypatch.setenv("HW_BOARD_DB", str(_incident_board(tmp_path)))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "me")
    rc = hw_run.main(["task", "--plan-only", "--agent", "glm-pi", "Shopware kits colour picker"])
    assert rc == 2
    assert "shopware:kits" in json.loads(capsys.readouterr().out)["reason"]
    assert not stub_launch


def test_task_own_claim_and_no_claims_pass(
    plain_env, no_session_env, monkeypatch, tmp_path, capsys, stub_launch
):
    """Своя заявка на ту же сущность и отсутствие заявок — задание стартует."""
    own = _board(
        tmp_path,
        [("claude:me", "claude:me", ["shopware:kits"])],
        [("shopware:kits", "claude:me")],
    )
    monkeypatch.setenv("HW_BOARD_DB", str(own))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "me")
    rc = hw_run.main(["task", "--agent", "glm-pi", "Shopware kits colour picker"])
    assert rc == 0 and stub_launch == ["Shopware kits colour picker"]
    # доски нет вовсе — тоже старт
    empty = tmp_path / "no-board"
    empty.mkdir()
    monkeypatch.setenv("HW_BOARD_DB", str(empty / "board.db"))
    rc = hw_run.main(["task", "--agent", "glm-pi", "Shopware kits colour picker"])
    assert rc == 0 and len(stub_launch) == 2
    assert capsys.readouterr().err == ""


def test_task_board_read_error_fails_open_with_stderr(
    plain_env, no_session_env, monkeypatch, tmp_path, capsys, stub_launch
):
    """Ошибка чтения доски — fail-open со строкой в stderr, задание стартует."""
    bad = tmp_path / "board.db"
    bad.write_bytes(b"not a sqlite database at all" * 10)
    monkeypatch.setenv("HW_BOARD_DB", str(bad))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "me")
    rc = hw_run.main(["task", "--agent", "glm-pi", "Shopware kits colour picker"])
    assert rc == 0 and len(stub_launch) == 1
    err = capsys.readouterr().err
    assert "hw-run" in err and err.count("\n") <= 1 and "Traceback" not in err


@pytest.mark.parametrize("kind", ["directory", "symlink", "unreadable"])
def test_task_invalid_board_path_fails_open_with_stderr(
    plain_env, no_session_env, monkeypatch, tmp_path, capsys, stub_launch, kind
):
    path = tmp_path / "board"
    if kind == "directory":
        path.mkdir()
    elif kind == "symlink":
        path.symlink_to(tmp_path / "missing")
    else:
        path.write_bytes(b"not readable")
        path.chmod(0)
    monkeypatch.setenv("HW_BOARD_DB", str(path))
    rc = hw_run.main(["task", "--agent", "glm-pi", "shopware:kits"])
    assert rc == 0 and stub_launch
    assert "hw-run" in capsys.readouterr().err


def test_task_common_word_claim_does_not_refuse(
    plain_env, no_session_env, monkeypatch, tmp_path, capsys, stub_launch
):
    """П.3 (то же правило, что в гейте): живая заявка shopware:main не запрещает
    «check the main menu» — общие слова не совпадение."""
    board = _board(
        tmp_path,
        [("claude:other", "claude:other", ["shopware:main"])],
        [("shopware:main", "claude:other")],
    )
    monkeypatch.setenv("HW_BOARD_DB", str(board))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "me")
    rc = hw_run.main(["task", "--agent", "glm-pi", "check the main menu"])
    assert rc == 0 and len(stub_launch) == 1


def test_task_claim_follows_current_owner_after_handoff(
    plain_env, no_session_env, monkeypatch, tmp_path, capsys, stub_launch
):
    """П.6: держатель — текущий entries.owner (handoff меняет владельца, не id):
    прежний владелец получает отказ, получатель — старт."""
    board = _board(
        tmp_path,
        [("claude:a", "claude:b", ["shopware:kits"])],  # handoff a→b: id остался
        [("shopware:kits", "claude:a")],
    )
    monkeypatch.setenv("HW_BOARD_DB", str(board))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "a")
    rc = hw_run.main(["task", "--agent", "glm-pi", "Shopware kits colour picker"])
    assert rc == 2
    assert "сущность shopware:kits ведёт claude:b" in json.loads(capsys.readouterr().out)["reason"]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "b")
    rc = hw_run.main(["task", "--agent", "glm-pi", "Shopware kits colour picker"])
    assert rc == 0 and len(stub_launch) == 1
