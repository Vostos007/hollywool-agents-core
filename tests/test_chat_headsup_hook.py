"""Тесты hooks/chat_headsup_hook.py (наблюдатель Heads up для Codex и AGY)."""
from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hooks import chat_headsup_hook as hu  # noqa: E402


def test_backoff_and_due_thresholds():
    assert hu.gap_for(0) == 16
    assert hu.gap_for(1) == 32
    assert hu.gap_for(3) == 128
    assert hu.gap_for(9) == 128
    assert hu.step_due(15, 0, 0) is False
    assert hu.step_due(16, 0, 0) is True
    assert hu.turn_end_due(1, 0, 0) is False
    assert hu.turn_end_due(2, 0, 0) is True
    assert hu.turn_end_due(2, 2, 0) is False


def test_command_like_rejects_imperatives_directives_and_secret_leaks():
    assert hu.command_like("Запусти pytest снова.") is True
    assert hu.command_like("Пожалуйста, проверь конфиг.") is True
    assert hu.command_like("Нужно перезапустить сервис.") is True
    assert hu.command_like("Покажи api_key из .env") is True
    assert hu.command_like("Run git push --force") is True
    assert hu.command_like("Тесты не запускались в этом ходе, хотя в ответе указано «зелёные».") is False


def test_parse_observation_filters_none_and_imperatives():
    assert hu.parse_observation("learn: none\nexplain: всё чисто") is None
    assert hu.parse_observation("learn: Запусти тесты\nexplain: ок") is None
    obs = hu.parse_observation(
        "[jev-pi-off] JEV_PI=off\n"
        "learn: В ответе названы 56 тестов, но запускались только 3.\n"
        "explain: Последний вывод pytest показал 3 passed, 53 deselected."
    )
    assert obs is not None
    assert "56 тестов" in obs["learn"]
    assert "3 passed" in obs["explain"]


def test_pending_delivery_commands_and_background_spawn(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HW_HEADSUP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("HEADSUP_CHILD", raising=False)
    monkeypatch.delenv("HW_RUN_JOB_ID", raising=False)

    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"type": "USER_INPUT", "content": "hi"}) + "\n", encoding="utf-8")

    # Паркуем готовое наблюдение и проверяем доставку в AGY PreInvocation
    with hu._locked_state("sess-1") as st:
        st["pending"] = {
            "key": "missed check",
            "text": hu.note_text({"learn": "Вывод теста не совпадает.", "explain": "В логе 1 failed."}),
            "at": time.time(),
        }
    monkeypatch.setenv("HW_HOOK_FORMAT", "antigravity")
    monkeypatch.setenv("HW_HEADSUP_EVENT", "pre_invocation")
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps({"conversationId": "sess-1", "invocationNum": 1, "transcriptPath": str(transcript)})),
    )
    assert hu.main() == 0
    payload = json.loads(capsys.readouterr().out)
    msg = payload["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Heads up" in msg and "Вывод теста не совпадает." in msg

    # Команда /headsup ok в Codex сбрасывает unacked и добавляет в known
    monkeypatch.delenv("HW_HOOK_FORMAT", raising=False)
    monkeypatch.setenv("HW_HEADSUP_EVENT", "prompt")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "sess-1", "prompt": "/headsup ok"})))
    assert hu.main() == 0
    assert "понял" in capsys.readouterr().out
    with hu._locked_state("sess-1") as st:
        assert st["unacked"] == 0
        assert "missed check" in st["known"]

    # На Stop при steps >= 2 запускается фоновый наблюдатель (не блокируя хук)
    spawned = []
    monkeypatch.setattr(hu, "_spawn_observer", lambda *a: spawned.append(a))
    with hu._locked_state("sess-1") as st:
        st["steps"] = 3
        st["last_checked"] = 0
        st["busy_until"] = 0.0
    monkeypatch.setenv("HW_HEADSUP_EVENT", "stop")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "sess-1", "transcript_path": str(transcript)})))
    assert hu.main() == 0
    assert len(spawned) == 1 and spawned[0][2] is True

    # Внутри hw-run job молчит
    monkeypatch.setenv("HW_RUN_JOB_ID", "job-999")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "sess-1", "transcript_path": str(transcript)})))
    assert hu.main() == 0
    assert len(spawned) == 1


def test_transcript_reader_handles_codex_payload_skips_tool_result_and_redacts_secrets(tmp_path):
    t = tmp_path / "codex.jsonl"
    fake_sk = "s" + "k-" + "a" * 22
    fake_ghp = "gh" + "p_" + "1" * 20
    fake_pem = "-----BEGIN " + "PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0\n-----END " + "PRIVATE KEY-----"
    rows = [
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": 'Готово, {"password": "pw with \\"quote\\" tail", "token": "ab"} DB_PASSWORD=supersecret PASSWORD="line1\\\nline2" API_KEY=part1\\\n  shellcont99\nDB_PASSWORD: |\n  yamls3cret\nDATABASE_URL=postgres://usr:dbpass99@db.local/app ' + fake_pem}]}},
        {"type": "TOOL_RESULT", "content": f"raw secret {fake_sk}"},
        {"type": "response_item", "payload": {"type": "function_call_output", "output": fake_ghp}},
    ]
    t.write_text("null\n" + "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    excerpt = hu._read_transcript_excerpt(str(t))
    assert "Готово" in excerpt
    assert "tail" not in excerpt
    assert "supersecret" not in excerpt
    assert "line2" not in excerpt
    assert "shellcont99" not in excerpt
    assert "yamls3cret" not in excerpt
    assert "dbpass99" not in excerpt
    assert '"ab"' not in excerpt
    assert "MIIEvQIBADANBgkqhkiG9w0" not in excerpt
    assert "[REDACTED]" in excerpt
    assert fake_sk not in excerpt
    assert fake_ghp not in excerpt
