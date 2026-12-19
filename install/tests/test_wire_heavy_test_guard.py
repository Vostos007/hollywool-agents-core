"""Тесты установщика install/wire_heavy_test_guard.py."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "install"))

import wire_heavy_test_guard as whg


def test_wire_and_restore_preserves_foreign_hooks(tmp_path):
    claude = tmp_path / ".claude" / "settings.json"
    codex = tmp_path / ".codex" / "hooks.json"
    agy = tmp_path / ".gemini" / "config" / "hooks.json"
    claude.parent.mkdir(parents=True)
    codex.parent.mkdir(parents=True)
    agy.parent.mkdir(parents=True)

    claude.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo keep-c"}]}, {"matcher": "EmptyForeign", "hooks": []}]}}), encoding="utf-8")
    codex.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "echo keep-x"}]}]}}), encoding="utf-8")
    agy.write_text(json.dumps({"orca-status": {"Stop": []}, whg.AGY_GROUP: {"SessionStart": [{"type": "command", "command": "echo keep-a"}]}}), encoding="utf-8")

    assert whg.wire_claude(claude) == "поставлено"
    assert whg.wire_claude(claude) == "уже стоит"
    assert whg.wire_codex(codex) == "поставлено"
    assert whg.wire_codex(codex) == "уже стоит"
    assert whg.wire_agy(agy) == "поставлено"
    assert whg.wire_agy(agy) == "уже стоит"

    assert whg.wire_claude(claude, restore=True) == "снято"
    assert whg.wire_claude(claude, restore=True) == "нет записи"
    assert whg.wire_codex(codex, restore=True) == "снято"
    assert whg.wire_codex(codex, restore=True) == "нет записи"
    assert whg.wire_agy(agy, restore=True) == "снято"
    assert whg.wire_agy(agy, restore=True) == "нет записи"

    c_after = json.loads(claude.read_text())["hooks"]["PreToolUse"]
    assert c_after[0]["hooks"][0]["command"] == "echo keep-c"
    assert c_after[1] == {"matcher": "EmptyForeign", "hooks": []}
    assert json.loads(codex.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "echo keep-x"
    a_after = json.loads(agy.read_text())
    assert "orca-status" in a_after
    assert a_after[whg.AGY_GROUP]["SessionStart"][0]["command"] == "echo keep-a"
    assert "PreToolUse" not in a_after[whg.AGY_GROUP]


def _run_fallback(command: str) -> str:
    """Запустить команду хука, когда скрипта нет (как в песочнице ревью): что получит AGY."""
    import subprocess
    env = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent-home-for-test"}
    return subprocess.run(["sh", "-c", command], input="{}", capture_output=True, text=True,
                          env=env, timeout=10, check=True).stdout


def test_agy_fallback_without_script_is_an_explicit_allow():
    """agy 1.5.28 считает `{}` без decision отказом: без скрипта хук обязан разрешать явно
    (иначе ревьюер agy не может вызвать ни одного инструмента, проба 11.12)."""
    assert json.loads(_run_fallback(whg.AGY_CMD)) == {"decision": "allow"}
    assert json.loads(_run_fallback(whg.LEGACY_AGY_CMD)) == {}  # прежнее поведение, которое заменяем


def test_install_upgrades_legacy_agy_entry_in_place(tmp_path):
    agy = tmp_path / "hooks.json"
    legacy = {"type": "command", "command": whg.LEGACY_AGY_CMD, "timeout": 5}
    foreign = {"type": "command", "command": "echo keep"}
    agy.write_text(json.dumps({whg.AGY_GROUP: {"PreToolUse": [
        {"matcher": "run_command", "hooks": [foreign]}, {"matcher": "*", "hooks": [legacy]}]}}))
    assert whg.wire_agy(agy) == "обновлено"
    groups = json.loads(agy.read_text())[whg.AGY_GROUP]["PreToolUse"]
    assert groups[0]["hooks"] == [foreign]
    assert groups[1]["hooks"] == [{"type": "command", "command": whg.AGY_CMD, "timeout": 5}]
    assert whg.wire_agy(agy) == "уже стоит"


def test_restore_removes_legacy_agy_entry(tmp_path):
    agy = tmp_path / "hooks.json"
    agy.write_text(json.dumps({whg.AGY_GROUP: {"PreToolUse": [{"matcher": "*", "hooks": [
        {"type": "command", "command": whg.LEGACY_AGY_CMD, "timeout": 5}]}]}}))
    assert whg.wire_agy(agy, restore=True) == "снято"
    assert whg.AGY_GROUP not in json.loads(agy.read_text())
