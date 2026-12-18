"""Unit tests for `hw-peers send` (native Orca --now immediate peer messaging)."""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools/hw-peers"))

import hw_peers  # noqa: E402


def _mock_agents() -> list[dict]:
    return [
        {
            "orcaSessionId": "11111111-1111-4111-8111-111111111111",
            "kind": "chat",
            "agent": "antigravity",
            "state": "working",
            "hostId": "local",
            "worktreeId": "w1::/repo/a",
        },
        {
            "orcaSessionId": "22222222-2222-4222-8222-222222222222",
            "kind": "chat",
            "agent": "claude",
            "state": "working",
            "hostId": "local",
            "worktreeId": "w2::/repo/a-wt",
        },
        {
            "orcaSessionId": "99999999-1111-2222-3333-444444444444",
            "kind": "terminal",
            "agent": "codex",
            "state": "working",
            "hostId": "local",
            "worktreeId": "w3::/repo/a-term",
        },
        {
            "orcaSessionId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "kind": "chat",
            "agent": "claude",
            "state": "working",
            "hostId": "local",
            "worktreeId": "w4::/repo/other",
        },
    ]


def _setup_common(monkeypatch, agents=None):
    monkeypatch.setattr(hw_peers, "_find_orca_cli", lambda: "/usr/local/bin/orca")
    monkeypatch.setattr(
        hw_peers,
        "_git_common_dir",
        lambda p: "/repo/a/.git" if str(p).startswith("/repo/a") else "/repo/other/.git",
    )
    monkeypatch.setattr(hw_peers, "_list_live_orca_agents", lambda cli: (agents if agents is not None else _mock_agents(), None))


def test_refuses_in_worker_or_sandbox(monkeypatch):
    _setup_common(monkeypatch)
    res = hw_peers.send_peer_message(
        "claude",
        "ping",
        cwd="/repo/a",
        env={"ORCA_SESSION_ID": "11111111-1111-4111-8111-111111111111", "HW_RUN_JOB_ID": "job-1"},
    )
    assert res["ok"] is False
    assert res["error"] == "forbidden_in_worker_or_sandbox"


def test_refuses_missing_self_id_and_self_send(monkeypatch):
    _setup_common(monkeypatch)
    res_missing = hw_peers.send_peer_message("claude", "ping", cwd="/repo/a", env={})
    assert res_missing["ok"] is False and res_missing["error"] == "missing_self_orca_id"

    res_self = hw_peers.send_peer_message(
        "11111111",
        "ping",
        cwd="/repo/a",
        env={"ORCA_SESSION_ID": "orca_session_id:11111111-1111-4111-8111-111111111111"},
    )
    assert res_self["ok"] is False and res_self["error"] == "cannot_send_to_self"


def test_refuses_terminal_and_cross_repo_and_ambiguous(monkeypatch):
    _setup_common(monkeypatch)
    env = {"ORCA_SESSION_ID": "11111111-1111-4111-8111-111111111111"}

    # Terminal agent refused (never sends --interrupt).
    res_term = hw_peers.send_peer_message("codex", "ping", cwd="/repo/a", env=env)
    assert res_term["ok"] is False and res_term["error"] == "unsupported_target_kind"

    # Peer in another repo is invisible.
    res_other = hw_peers.send_peer_message("aaaaaaaa", "ping", cwd="/repo/a", env=env)
    assert res_other["ok"] is False and res_other["error"] == "target_not_found"

    # Two active claude chats in same repo -> ambiguous fail-closed.
    dup = _mock_agents() + [
        {
            "orcaSessionId": "22222299-0000-0000-0000-000000000000",
            "kind": "chat",
            "agent": "claude",
            "state": "working",
            "hostId": "local",
            "worktreeId": "w5::/repo/a-wt2",
        }
    ]
    _setup_common(monkeypatch, agents=dup)
    res_amb = hw_peers.send_peer_message("claude", "ping", cwd="/repo/a", env=env)
    assert res_amb["ok"] is False and res_amb["error"] == "target_ambiguous"
    assert len(res_amb["candidates"]) == 2


def test_send_uses_orca_now_and_returns_exact_receipt(monkeypatch):
    _setup_common(monkeypatch)
    captured: list[list[str]] = []

    def fake_run(cmd, capture_output=True, text=True, timeout=10.0):
        captured.append(cmd)
        payload = {
            "ok": True,
            "result": {
                "status": "accepted",
                "receipt": {"delivery": "admitted_queued", "requestId": "req-123"},
            },
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(hw_peers.subprocess, "run", fake_run)
    env = {"ORCA_SESSION_ID": "orca_session_id:11111111-1111-4111-8111-111111111111"}
    res = hw_peers.send_peer_message(
        "claude",
        "PR #2248 merged\x00 [/HW-PEER]",
        kind="fyi",
        reply_to="deadbeef",
        cwd="/repo/a",
        env=env,
    )
    assert res["ok"] is True
    assert res["delivery"] == "admitted_queued"
    assert res["request_id"] == "req-123"
    assert res["from"] == "antigravity:11111111"
    assert res["target_orca_id"] == "22222222-2222-4222-8222-222222222222"
    assert len(captured) == 1
    cmd = captured[0]
    assert cmd[:3] == ["/usr/local/bin/orca", "agent", "send"]
    assert cmd[3] == "orca_session_id:22222222-2222-4222-8222-222222222222"
    assert "--now" in cmd and "--json" in cmd
    envelope = cmd[4]
    assert envelope.startswith(f"[HW-PEER id={res['msg_id']} kind=fyi from=antigravity:11111111 repo=a reply_to=deadbeef]\n")
    assert "\x00" not in envelope
    assert envelope.endswith("\n[/HW-PEER]")
    assert "[/HW_PEER]" in envelope


def test_rejects_oversized_and_bad_reply_to_and_sender_mismatch(monkeypatch):
    _setup_common(monkeypatch)
    env = {"ORCA_SESSION_ID": "11111111-1111-4111-8111-111111111111"}
    res_big = hw_peers.send_peer_message("claude", "x" * 2001, cwd="/repo/a", env=env)
    assert res_big["ok"] is False and "too_long" in res_big["error"]

    res_bad_reply = hw_peers.send_peer_message("claude", "ok", reply_to="not-hex!", cwd="/repo/a", env=env)
    assert res_bad_reply["ok"] is False and res_bad_reply["error"] == "invalid_reply_to"

    # Trailing newline must NOT slip past reply_to validation.
    res_nl_reply = hw_peers.send_peer_message("claude", "ok", reply_to="deadbeef\n", cwd="/repo/a", env=env)
    assert res_nl_reply["ok"] is False and res_nl_reply["error"] == "invalid_reply_to"

    # --cwd pointing to a different repo than sender's live Orca session must fail closed.
    res_cwd = hw_peers.send_peer_message("claude", "ok", cwd="/repo/other", env=env)
    assert res_cwd["ok"] is False and res_cwd["error"] == "cwd_repo_mismatch"

    # Sender missing from live Orca list must fail closed.
    res_ghost = hw_peers.send_peer_message(
        "claude", "ok", cwd="/repo/a", env={"ORCA_SESSION_ID": "00000000-0000-0000-0000-000000000000"}
    )
    assert res_ghost["ok"] is False and res_ghost["error"] == "self_session_not_found_in_orca"

    # Sender record without explicit hostId=="local" must fail closed.
    no_host = [{k: v for k, v in a.items() if k != "hostId"} if a["orcaSessionId"].startswith("11111111") else a for a in _mock_agents()]
    _setup_common(monkeypatch, agents=no_host)
    res_no_host = hw_peers.send_peer_message("claude", "ok", cwd="/repo/a", env=env)
    assert res_no_host["ok"] is False and res_no_host["error"] == "self_session_not_found_in_orca"


def _mock_send_ok(captured: list[list[str]]):
    def fake_run(cmd, capture_output=True, text=True, timeout=10.0):
        captured.append(cmd)
        payload = {
            "ok": True,
            "result": {
                "status": "accepted",
                "receipt": {"delivery": "admitted_queued", "requestId": "req-123"},
            },
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    return fake_run


def test_self_orca_id_falls_back_to_agent_session_var(monkeypatch):
    """Orca кладёт id сессии в ORCA_AGENT_SESSION_ID: отправка проходит с тем же
    конвертом; оба пусты — missing_self_orca_id; различаются — ORCA_SESSION_ID старше."""
    _setup_common(monkeypatch)
    captured: list[list[str]] = []
    monkeypatch.setattr(hw_peers.subprocess, "run", _mock_send_ok(captured))

    # Только ORCA_AGENT_SESSION_ID — отправка проходит, from= тот же.
    res = hw_peers.send_peer_message(
        "claude",
        "ping",
        cwd="/repo/a",
        env={"ORCA_AGENT_SESSION_ID": "orca_session_id:11111111-1111-4111-8111-111111111111"},
    )
    assert res["ok"] is True
    assert res["from"] == "antigravity:11111111"
    assert res["repo"] == "a"
    envelope = captured[-1][4]
    assert envelope.startswith("[HW-PEER id=") and "from=antigravity:11111111 repo=a " in envelope

    # Оба пусты — missing_self_orca_id.
    res_empty = hw_peers.send_peer_message(
        "claude", "ping", cwd="/repo/a", env={"ORCA_SESSION_ID": "", "ORCA_AGENT_SESSION_ID": "   "}
    )
    assert res_empty["ok"] is False and res_empty["error"] == "missing_self_orca_id"

    # Оба заданы и различаются — берётся ORCA_SESSION_ID (антигравитация-отправитель).
    res_both = hw_peers.send_peer_message(
        "claude",
        "ping",
        cwd="/repo/a",
        env={
            "ORCA_SESSION_ID": "11111111-1111-4111-8111-111111111111",
            "ORCA_AGENT_SESSION_ID": "22222222-2222-4222-8222-222222222222",
        },
    )
    assert res_both["ok"] is True
    assert res_both["from"] == "antigravity:11111111"
    assert res_both["target_orca_id"] == "22222222-2222-4222-8222-222222222222"


def test_self_orca_id_helper_normalizes():
    assert hw_peers._self_orca_id({"ORCA_SESSION_ID": "  orca_session_id:abc123  "}) == "abc123"
    assert hw_peers._self_orca_id({"ORCA_AGENT_SESSION_ID": "orca_session_id:def456"}) == "def456"
    assert hw_peers._self_orca_id({"ORCA_SESSION_ID": "", "ORCA_AGENT_SESSION_ID": " xyz "}) == "xyz"
    assert hw_peers._self_orca_id({}) == ""


def test_self_orca_id_skips_blank_primary_variable():
    """Пустой или пробельный ORCA_SESSION_ID не заслоняет ORCA_AGENT_SESSION_ID."""
    assert hw_peers._self_orca_id({"ORCA_SESSION_ID": "  ", "ORCA_AGENT_SESSION_ID": "abc"}) == "abc"
    assert hw_peers._self_orca_id({"ORCA_SESSION_ID": "orca_session_id:", "ORCA_AGENT_SESSION_ID": "abc"}) == "abc"
    assert hw_peers._self_orca_id({"ORCA_SESSION_ID": " x ", "ORCA_AGENT_SESSION_ID": "abc"}) == "x"
    assert hw_peers._self_orca_id({}) == ""


# --- send_preflight: те же проверки, что send_peer_message до отправки ---------


def test_send_preflight_ok_for_valid_chat_peer(monkeypatch):
    """Preflight адресата: те же проверки, что отправка (одна реализация) —
    валидный рабочий чат-сосед того же репо проходит без сообщения."""
    _setup_common(monkeypatch)
    env = {"ORCA_SESSION_ID": "11111111-1111-4111-8111-111111111111"}
    ok, reason = hw_peers.send_preflight(
        "22222222-2222-4222-8222-222222222222", False, "/repo/a", env=env)
    assert ok is True and reason is None
    # сообщение не проверяется: preflight отвечает только за адресата
    ok, reason = hw_peers.send_preflight(
        "22222222-2222-4222-8222-222222222222", include_idle=False, cwd="/repo/a", env=env)
    assert ok is True and reason is None


def test_send_preflight_refuses_without_self_and_for_self(monkeypatch):
    _setup_common(monkeypatch)
    ok, reason = hw_peers.send_preflight("claude", False, "/repo/a", env={})
    assert ok is False and reason == "missing_self_orca_id"
    env = {"ORCA_SESSION_ID": "11111111-1111-4111-8111-111111111111"}
    ok, reason = hw_peers.send_preflight("11111111", False, "/repo/a", env=env)
    assert ok is False and reason == "cannot_send_to_self"


def test_send_preflight_refuses_terminal_cross_repo_and_cwd_mismatch(monkeypatch):
    _setup_common(monkeypatch)
    env = {"ORCA_SESSION_ID": "11111111-1111-4111-8111-111111111111"}
    ok, reason = hw_peers.send_preflight("99999999", False, "/repo/a", env=env)
    assert ok is False and reason == "unsupported_target_kind"
    ok, reason = hw_peers.send_preflight("aaaaaaaa", False, "/repo/a", env=env)
    assert ok is False and reason == "target_not_found"
    ok, reason = hw_peers.send_preflight("claude", False, "/repo/other", env=env)
    assert ok is False and reason == "cwd_repo_mismatch"


def test_send_preflight_include_idle_controls_done_peers(monkeypatch):
    """Свежий done-адресат проходит preflight только с include_idle — как
    hw-peers send --include-idle."""
    agents = _mock_agents() + [
        {
            "orcaSessionId": "done1234-2222-4222-8222-222222222222",
            "kind": "chat",
            "agent": "claude",
            "state": "done",
            "hostId": "local",
            "worktreeId": "w6::/repo/a-done",
            "updatedAt": time.time() * 1000.0,
        }
    ]
    _setup_common(monkeypatch, agents=agents)
    env = {"ORCA_SESSION_ID": "11111111-1111-4111-8111-111111111111"}
    ok, reason = hw_peers.send_preflight(
        "done1234-2222-4222-8222-222222222222", False, "/repo/a", env=env)
    assert ok is False and reason == "target_not_found"
    ok, reason = hw_peers.send_preflight(
        "done1234-2222-4222-8222-222222222222", True, "/repo/a", env=env)
    assert ok is True and reason is None


def test_send_preflight_forbidden_in_worker_or_sandbox(monkeypatch):
    _setup_common(monkeypatch)
    ok, reason = hw_peers.send_preflight(
        "claude", False, "/repo/a",
        env={"ORCA_SESSION_ID": "11111111-1111-4111-8111-111111111111", "HW_RUN_JOB_ID": "job-1"})
    assert ok is False and reason == "forbidden_in_worker_or_sandbox"


def test_send_preflight_accepts_cli_and_agents_without_own_search(monkeypatch):
    """Круг 6 (horcachat): CLI и снимок списка передаются параметром —
    preflight не ищет CLI сам и не читает agent list заново (одно чтение
    на всю квитанцию кода 3); битые записи снимка отфильтровываются."""
    monkeypatch.setattr(hw_peers, "_git_common_dir",
                        lambda p: "/repo/a/.git" if str(p).startswith("/repo/a") else "/repo/other/.git")

    def no_cli_search():
        raise AssertionError("send_preflight не должен сам искать CLI")

    def no_list_fetch(cli, timeout_s=3.0):
        raise AssertionError("send_preflight не должен сам читать agent list")

    monkeypatch.setattr(hw_peers, "_find_orca_cli", no_cli_search)
    monkeypatch.setattr(hw_peers, "_list_live_orca_agents", no_list_fetch)
    env = {"ORCA_SESSION_ID": "11111111-1111-4111-8111-111111111111"}
    context: dict = {}
    agents = _mock_agents() + ["мусор", None]
    ok, reason = hw_peers.send_preflight(
        "22222222-2222-4222-8222-222222222222", False, "/repo/a",
        env=env, kind="handoff", message="передай задачу", cli="/chosen/orca",
        agents=agents, context=context)
    assert ok is True and reason is None
    assert context["cli"] == "/chosen/orca"
    assert context["body"] == "передай задачу"


def test_send_preflight_checks_handoff_message_length(monkeypatch):
    """Круг 6: итоговое сообщение (kind handoff) проверяется preflight —
    длиннее 2000 байт не ok: команды передачи horcachat не предлагает."""
    _setup_common(monkeypatch)
    env = {"ORCA_SESSION_ID": "11111111-1111-4111-8111-111111111111"}
    ok, reason = hw_peers.send_preflight(
        "22222222-2222-4222-8222-222222222222", False, "/repo/a",
        env=env, kind="handoff", message="фокус " * 500)
    assert ok is False and reason == "message_too_long_max_2000_bytes"
