"""Тесты install/wire_chat_assist.py (подключение prompt-enhancer и chat-headsup в Codex и AGY)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from install import wire_chat_assist as wca  # noqa: E402


def test_wire_codex_and_agy_idempotent_restore_mode_and_fail_open(tmp_path):
    codex = wca.codex_target(tmp_path)
    agy = wca.agy_target(tmp_path)
    codex.parent.mkdir(parents=True, exist_ok=True)
    agy.parent.mkdir(parents=True, exist_ok=True)

    # Чужой хук в той же группе и права 0600 должны сохраниться
    codex.write_text(
        json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo keep"}]}]}}),
        encoding="utf-8",
    )
    os.chmod(codex, 0o600)
    agy.write_text(
        json.dumps({"orca-status": {"PreInvocation": [{"type": "command", "command": "echo orca"}]}}),
        encoding="utf-8",
    )
    os.chmod(agy, 0o600)

    assert wca.wire_codex(codex) == "поставлено"
    assert wca.wire_codex(codex) == "уже есть"
    assert wca.wire_agy(agy) == "поставлено"
    assert wca.wire_agy(agy) == "уже есть"

    # prompt-enhancer подключён и в Codex UserPromptSubmit, и в AGY PreInvocation группы hollywool-chat-assist
    c_wired = json.loads(codex.read_text(encoding="utf-8"))
    c_cmds = [h.get("command", "") for g in c_wired["hooks"]["UserPromptSubmit"] for h in g.get("hooks", [])]
    assert any("prompt_enhancer_hook.py" in cmd for cmd in c_cmds)
    a_wired = json.loads(agy.read_text(encoding="utf-8"))
    a_cmds = [h.get("command", "") for h in a_wired[wca.AGY_GROUP]["PreInvocation"]]
    assert any("prompt_enhancer_hook.py" in cmd for cmd in a_cmds)

    assert stat.S_IMODE(codex.stat().st_mode) == 0o600
    assert stat.S_IMODE(agy.stat().st_mode) == 0o600

    # Fail-open при отсутствующем файле: Codex -> rc=0 пустой stdout, AGY -> rc=0 валидный JSON {}
    c_data = json.loads(codex.read_text(encoding="utf-8"))
    cmd = c_data["hooks"]["UserPromptSubmit"][1]["hooks"][0]["command"]
    proc = subprocess.run(cmd, shell=True, env={**os.environ, "HOME": str(tmp_path)}, capture_output=True, text=True)
    assert proc.returncode == 0 and proc.stdout == ""

    a_data = json.loads(agy.read_text(encoding="utf-8"))
    agy_cmd = a_data[wca.AGY_GROUP]["PreInvocation"][0]["command"]
    aproc = subprocess.run(agy_cmd, shell=True, env={**os.environ, "HOME": str(tmp_path)}, capture_output=True, text=True)
    assert aproc.returncode == 0 and json.loads(aproc.stdout) == {}

    # Добавляем чужой хук прямо в наши группы (включая упоминание имени скрипта) — restore не должен его удалить
    c_data["hooks"]["UserPromptSubmit"][1]["hooks"].append({"type": "command", "command": "echo hooks/prompt_enhancer_hook.py"})
    codex.write_text(json.dumps(c_data), encoding="utf-8")
    a_data[wca.AGY_GROUP]["PreInvocation"].append({"type": "command", "command": "echo hooks/chat_headsup_hook.py"})
    agy.write_text(json.dumps(a_data), encoding="utf-8")

    assert wca.wire_codex(codex, restore=True) == "снято"
    assert wca.wire_codex(codex, restore=True) == "нет записи"
    assert wca.wire_agy(agy, restore=True) == "снято"
    assert wca.wire_agy(agy, restore=True) == "нет записи"

    c_after = json.loads(codex.read_text(encoding="utf-8"))
    all_cmds = [h["command"] for g in c_after["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
    assert "echo keep" in all_cmds
    assert "echo hooks/prompt_enhancer_hook.py" in all_cmds
    assert c_after["hooks"]["PostToolUse"] == []
    assert c_after["hooks"]["Stop"] == []

    a_after = json.loads(agy.read_text(encoding="utf-8"))
    assert "orca-status" in a_after
    assert [h["command"] for h in a_after[wca.AGY_GROUP]["PreInvocation"]] == ["echo hooks/chat_headsup_hook.py"]


def test_save_cleans_up_temp_file_on_replace_failure(tmp_path, monkeypatch):
    import os
    import pytest

    target = tmp_path / "hooks.json"
    target.write_text('{"keep": 1}\n', encoding="utf-8")

    def boom(src, dst):
        raise PermissionError("denied")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(PermissionError):
        wca._save(target, {"new": 2})
    assert target.read_text(encoding="utf-8") == '{"keep": 1}\n'
    assert list(tmp_path.iterdir()) == [target]
