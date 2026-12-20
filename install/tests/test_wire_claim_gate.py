"""Тесты установщика install/wire_claim_gate.py (гейт раздачи по заявке)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "install"))

import wire_claim_gate as wcg


def _without_managed(data):
    """Те же настройки без помеченной записи установщика; группы остаются."""
    out = json.loads(json.dumps(data))
    for group in out["hooks"]["PreToolUse"]:
        group["hooks"] = [h for h in group["hooks"] if not wcg.is_managed(h.get("command"))]
    return out


def test_wire_and_restore_preserves_foreign_hooks(tmp_path):
    claude = tmp_path / ".claude" / "settings.json"
    codex = tmp_path / ".codex" / "hooks.json"
    agy = tmp_path / ".gemini" / "config" / "hooks.json"
    claude.parent.mkdir(parents=True)
    codex.parent.mkdir(parents=True)
    agy.parent.mkdir(parents=True)

    claude.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo keep-c"}]},
        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [{"type": "command", "command": "echo keep-agent"}]},
    ]}}), encoding="utf-8")
    codex.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "echo keep-x"}]}]}}), encoding="utf-8")
    agy.write_text(json.dumps({"orca-status": {"Stop": []}, wcg.AGY_GROUP: {"SessionStart": [{"type": "command", "command": "echo keep-a"}]}}), encoding="utf-8")

    assert wcg.wire_claude(claude) == "поставлено"
    assert wcg.wire_claude(claude) == "уже стоит"
    assert wcg.wire_codex(codex) == "поставлено"
    assert wcg.wire_codex(codex) == "уже стоит"
    assert wcg.wire_agy(agy) == "поставлено"
    assert wcg.wire_agy(agy) == "уже стоит"

    # переустановка не дублирует и не трогает чужие matcher-группы
    assert claude == claude
    groups = json.loads(claude.read_text())["hooks"]["PreToolUse"]
    assert len(groups) == 2
    assert sum(any(wcg.is_managed(h.get("command")) for h in g.get("hooks", [])) for g in groups) == 1
    assert any(h.get("command") == "echo keep-agent" for h in groups[1]["hooks"])

    assert wcg.wire_claude(claude, restore=True) == "снято"
    assert wcg.wire_claude(claude, restore=True) == "нет записи"
    assert wcg.wire_codex(codex, restore=True) == "снято"
    assert wcg.wire_codex(codex, restore=True) == "нет записи"
    assert wcg.wire_agy(agy, restore=True) == "снято"
    assert wcg.wire_agy(agy, restore=True) == "нет записи"

    c_after = json.loads(claude.read_text())["hooks"]["PreToolUse"]
    assert c_after[0]["hooks"][0]["command"] == "echo keep-c"
    assert c_after[1]["hooks"] == [{"type": "command", "command": "echo keep-agent"}]
    assert json.loads(codex.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "echo keep-x"
    a_after = json.loads(agy.read_text())
    assert "orca-status" in a_after
    assert a_after[wcg.AGY_GROUP]["SessionStart"][0]["command"] == "echo keep-a"
    assert "PreToolUse" not in a_after[wcg.AGY_GROUP]


def test_restore_preserves_preexisting_empty_target_groups(tmp_path):
    cases = (
        (wcg.wire_claude, {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": []}]}}),
        (wcg.wire_codex, {"hooks": {"PreToolUse": [{"hooks": []}]}}),
        (wcg.wire_agy, {wcg.AGY_GROUP: {"PreToolUse": [{"matcher": "*", "hooks": []}]}}),
    )
    for i, (wire, original) in enumerate(cases):
        path = tmp_path / str(i) / "settings.json"
        path.parent.mkdir()
        path.write_text(json.dumps(original), encoding="utf-8")
        assert wire(path) == "поставлено"
        assert wire(path, restore=True) == "снято"
        assert json.loads(path.read_text(encoding="utf-8")) == original


def test_restore_preserves_metadata_added_to_created_group(tmp_path):
    path = tmp_path / "settings.json"
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["hooks"]["PreToolUse"][0]["description"] = "foreign"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"] == [
        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [], "description": "foreign"}
    ]


def test_restore_preserves_foreign_entry_with_same_command(tmp_path):
    path = tmp_path / "settings.json"
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    foreign = {"type": "command", "command": wcg.CLAUDE_CODEX_CMD, "timeout": 99}
    data["hooks"]["PreToolUse"][0]["hooks"].append(foreign)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0]["hooks"] == [foreign]


def test_restore_does_not_remove_identical_hook_without_installation(tmp_path):
    path = tmp_path / "settings.json"
    original = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [
        {"type": "command", "command": wcg.CLAUDE_CODEX_CMD, "timeout": 5}]}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "уже стоит"
    assert wcg.wire_claude(path, restore=True) == "не подтверждено"
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_restore_removes_only_one_identical_entry(tmp_path):
    path = tmp_path / "settings.json"
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    hooks = data["hooks"]["PreToolUse"][0]["hooks"]
    hooks.append(dict(hooks[0]))
    path.write_text(json.dumps(data), encoding="utf-8")
    # раунд 5: две копии метки — чья из них, неизвестно: отказ без изменений
    assert wcg.wire_claude(path, restore=True) == "неоднозначно"
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_restore_does_not_match_group_with_extra_original_hook(tmp_path):
    path = tmp_path / "settings.json"
    a, b = {"type": "command", "command": "a"}, {"type": "command", "command": "b"}
    original = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [a]},
                                        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [a, b]}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    groups = data["hooks"]["PreToolUse"]
    groups[1]["hooks"].append(groups[0]["hooks"][-1])
    groups.pop(0)
    path.write_text(json.dumps(data), encoding="utf-8")
    # раунд 5: помеченная запись единственна и наша, где бы она ни лежала — снимается только она
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == _without_managed(data)


def test_restore_does_not_remove_group_missing_original_hooks(tmp_path):
    path = tmp_path / "settings.json"
    original = {"hooks": {"PreToolUse": [
        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [{"type": "command", "command": "first"}]},
        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [{"type": "command", "command": "second"}]}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    groups = data["hooks"]["PreToolUse"]
    groups[1]["hooks"].append(groups[0]["hooks"][-1])
    groups.pop(0)
    path.write_text(json.dumps(data), encoding="utf-8")
    # раунд 5: помеченная запись единственна и наша, где бы она ни лежала — снимается только она
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == _without_managed(data)


def test_restore_existing_group_with_foreign_hook_added(tmp_path):
    path = tmp_path / "settings.json"
    a, b, c = [{"type": "command", "command": s} for s in ("a", "b", "c")]
    original = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [a]},
                                        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [b]}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["hooks"]["PreToolUse"][0]["hooks"].append(c)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0]["hooks"] == [a, c]


def test_restore_existing_group_with_same_entry_in_other_group(tmp_path):
    path = tmp_path / "settings.json"
    a, b = [{"type": "command", "command": s} for s in ("a", "b")]
    original = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [a]},
                                        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [b]}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    groups = data["hooks"]["PreToolUse"]
    groups[1]["hooks"].append(dict(groups[0]["hooks"][-1]))
    path.write_text(json.dumps(data), encoding="utf-8")
    # раунд 5: копия помеченной записи в другой группе — отказ без изменений
    assert wcg.wire_claude(path, restore=True) == "неоднозначно"
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_restore_with_empty_target_and_other_same_matcher_group(tmp_path):
    path = tmp_path / "settings.json"
    original = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": []},
        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [{"type": "command", "command": "foreign"}]}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_restore_distinguishes_groups_by_original_hooks(tmp_path):
    path = tmp_path / "settings.json"
    first = {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [{"type": "command", "command": "first"}]}
    second = {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [{"type": "command", "command": "second"}]}
    original = {"hooks": {"PreToolUse": [first, second]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_restore_does_not_remove_new_group_when_original_hook_was_edited(tmp_path):
    path = tmp_path / "settings.json"
    original = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": []}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    groups = data["hooks"]["PreToolUse"]
    foreign = dict(groups[0]["hooks"][0])
    groups[0]["hooks"][0]["timeout"] = 9
    groups.insert(0, {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [foreign]})
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) != "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_restore_does_not_remove_other_group_when_counts_are_restored(tmp_path):
    path = tmp_path / "settings.json"
    original = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [], "id": "first"},
                                        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [], "id": "second"}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    groups = data["hooks"]["PreToolUse"]
    groups[1]["hooks"].append(groups[0]["hooks"][0])
    groups.pop(0)
    groups.append({"matcher": "Agent|Task|SendMessage|Workflow", "hooks": []})
    path.write_text(json.dumps(data), encoding="utf-8")
    # раунд 5: помеченная запись единственна и наша, где бы она ни лежала — снимается только она
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == _without_managed(data)


def test_restore_existing_group_after_distinct_matching_group_added(tmp_path):
    path = tmp_path / "settings.json"
    original = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [], "id": "first"}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    foreign = {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [], "id": "second"}
    data["hooks"]["PreToolUse"].append(foreign)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"] == [
        original["hooks"]["PreToolUse"][0], foreign]


def test_restore_created_group_after_unrelated_group_removed(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]}}), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["hooks"]["PreToolUse"].pop(0)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_restore_after_unrelated_group_removed(tmp_path):
    path = tmp_path / "settings.json"
    original = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []},
                                        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": []}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["hooks"]["PreToolUse"].pop(0)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"] == [
        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": []}]


def test_restore_does_not_remove_other_group_if_target_was_deleted(tmp_path):
    path = tmp_path / "settings.json"
    original = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [], "id": "first"},
                                        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [], "id": "second"}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    groups = data["hooks"]["PreToolUse"]
    groups[1]["hooks"].append(groups[0]["hooks"][0])
    groups.pop(0)
    path.write_text(json.dumps(data), encoding="utf-8")
    # раунд 5: помеченная запись единственна и наша, где бы она ни лежала — снимается только она
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == _without_managed(data)


def test_restore_does_not_remove_identical_hook_from_other_group(tmp_path):
    path = tmp_path / "settings.json"
    original = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [], "id": "first"},
                                        {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [], "id": "second"}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    groups = data["hooks"]["PreToolUse"]
    groups[1]["hooks"].append(groups[0]["hooks"].pop())
    path.write_text(json.dumps(data), encoding="utf-8")
    # раунд 5: помеченная запись единственна и наша, где бы она ни лежала — снимается только она
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == _without_managed(data)


def test_restore_refuses_ambiguous_duplicate_groups_without_deleting(tmp_path):
    path = tmp_path / "settings.json"
    original = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    groups = data["hooks"]["PreToolUse"]
    groups.insert(0, {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [dict(groups[-1]["hooks"][0])], "foreign": True})
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) == "неоднозначно"
    assert json.loads(path.read_text(encoding="utf-8")) == data
    groups.pop(0)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_main_restore_reports_ambiguous_group_as_failure(tmp_path):
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    groups = data["hooks"]["PreToolUse"]
    groups.append({**groups[0], "foreign": True})
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.main(["--home", str(tmp_path), "--restore"]) != 0
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_identical_duplicate_groups_remove_only_one_copy(tmp_path):
    path = tmp_path / "settings.json"
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    groups = data["hooks"]["PreToolUse"]
    groups.append(dict(groups[0]))
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) == "неоднозначно"
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_restore_does_not_remove_legacy_added_after_managed_group_removed(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{}', encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    foreign = {"matcher": "Agent|Task|Bash", "hooks": [
        {"type": "command", "command": wcg.CLAUDE_CODEX_CMD, "timeout": 5}]}
    data = {"hooks": {"PreToolUse": [foreign]}}
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) != "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_restore_preserves_legacy_entry_added_after_installation(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{}', encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    data = json.loads(path.read_text(encoding="utf-8"))
    legacy = {"matcher": "Agent|Task|Bash", "hooks": [
        {"type": "command", "command": wcg.CLAUDE_CODEX_CMD, "timeout": 5}]}
    data["hooks"]["PreToolUse"].append(legacy)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"] == [legacy]


def test_restore_preserves_legacy_entry_predating_installation(tmp_path):
    path = tmp_path / "settings.json"
    legacy = {"matcher": "Agent|Task|Bash", "hooks": [
        {"type": "command", "command": wcg.CLAUDE_CODEX_CMD, "timeout": 5}]}
    original = {"hooks": {"PreToolUse": [legacy]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_restore_does_not_guess_legacy_matcher_without_versioned_state(tmp_path):
    path = tmp_path / "settings.json"
    data = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|Bash", "hooks": [
        {"type": "command", "command": wcg.CLAUDE_CODEX_CMD, "timeout": 5}]}]}}
    path.write_text(json.dumps(data), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) == "не подтверждено"
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_restore_from_preexisting_empty_file(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("", encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_codex_restore_drops_only_created_group_with_later_empty_group(tmp_path):
    path = tmp_path / "settings.json"
    original = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}, {"hooks": []}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_codex(path) == "поставлено"
    assert wcg.wire_codex(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_reinstall_after_hook_removed_refreshes_preimage(tmp_path):
    path = tmp_path / "settings.json"
    assert wcg.wire_claude(path) == "поставлено"
    original = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": []}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_retry_install_refreshes_pending_preimage_after_user_change(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    save = wcg._save
    def fail(*args):
        raise OSError("synthetic install failure")
    monkeypatch.setattr(wcg, "_save", fail)
    import pytest
    with pytest.raises(OSError):
        wcg.wire_claude(path)
    monkeypatch.setattr(wcg, "_save", save)
    original = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": []}]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_failed_settings_write_is_not_reported_as_success(tmp_path, monkeypatch):
    """Состояние записано, настройки — нет: restore не находит метку и отказывает, повторная
    установка ставит новую метку (раунд 5)."""
    path = tmp_path / "settings.json"
    save = wcg._save
    def fail(*args):
        raise OSError("synthetic settings failure")
    monkeypatch.setattr(wcg, "_save", fail)
    import pytest
    with pytest.raises(OSError):
        wcg.wire_claude(path)
    monkeypatch.setattr(wcg, "_save", save)
    assert not path.exists()
    assert wcg.wire_claude(path, restore=True) == "не подтверждено"
    assert not path.exists()
    assert wcg.wire_claude(path) == "поставлено"
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert not path.exists()


def test_failed_install_preimage_does_not_authorize_foreign_hook(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    save = wcg._save
    def fail(*args):
        raise OSError("synthetic install failure")
    monkeypatch.setattr(wcg, "_save", fail)
    import pytest
    with pytest.raises(OSError):
        wcg.wire_claude(path)
    monkeypatch.setattr(wcg, "_save", save)
    foreign = {"hooks": {"PreToolUse": [{"matcher": "Agent|Task|SendMessage|Workflow", "hooks": [
        {"type": "command", "command": wcg.CLAUDE_CODEX_CMD, "timeout": 5}]}]}}
    path.write_text(json.dumps(foreign), encoding="utf-8")
    assert wcg.wire_claude(path, restore=True) != "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == foreign


def test_failed_restore_save_keeps_preimage_for_retry(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text('{}', encoding="utf-8")
    assert wcg.wire_claude(path) == "поставлено"
    save = wcg._save
    def fail(*args):
        raise OSError("synthetic save failure")
    monkeypatch.setattr(wcg, "_save", fail)
    import pytest
    with pytest.raises(OSError, match="synthetic save failure"):
        wcg.wire_claude(path, restore=True)
    monkeypatch.setattr(wcg, "_save", save)
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_main_wires_all_three_homes(tmp_path, capsys):
    assert wcg.main(["--home", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert out.count("поставлено") == 3
    claude = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    group = claude["hooks"]["PreToolUse"][0]
    assert group["matcher"] == "Agent|Task|SendMessage|Workflow"
    assert wcg.is_managed(group["hooks"][0]["command"])
    assert group["hooks"][0]["command"].endswith(wcg.CLAUDE_CODEX_CMD)
    assert wcg.CLAUDE_CODEX_CMD.endswith('hooks/claim_dispatch_gate.py"')
    agy = json.loads((tmp_path / ".gemini" / "config" / "hooks.json").read_text())
    agy_cmd = agy[wcg.AGY_GROUP]["PreToolUse"][0]["hooks"][0]["command"]
    assert wcg.is_managed(agy_cmd) and agy_cmd.endswith(wcg.AGY_CMD)
    assert wcg.AGY_CMD.startswith("HW_HOOK_FORMAT=antigravity ")
    codex_cmd = json.loads((tmp_path / ".codex" / "hooks.json").read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert wcg.is_managed(codex_cmd) and codex_cmd.endswith(wcg.CLAUDE_CODEX_CMD)
    # повтор — идемпотентен
    assert wcg.main(["--home", str(tmp_path)]) == 0
    assert capsys.readouterr().out.count("уже стоит") == 3


def test_restore_returns_original_content_and_removes_created_file(tmp_path):
    """Раунд 3, п.5: restore снимает только свои записи. Файлов не было — после
    install+restore их снова нет; файл был — его содержимое (чужие записи и прочие
    ключи) возвращается без наших записей (не побайтно: байтовый откат к preimage
    стирал бы чужие правки, сделанные после установки)."""
    # 1) Файлов не было: после install+restore их снова нет
    assert wcg.main(["--home", str(tmp_path)]) == 0
    claude = tmp_path / ".claude" / "settings.json"
    codex = tmp_path / ".codex" / "hooks.json"
    agy = tmp_path / ".gemini" / "config" / "hooks.json"
    assert claude.is_file() and codex.is_file() and agy.is_file()
    assert wcg.main(["--home", str(tmp_path), "--restore"]) == 0
    assert not claude.exists() and not codex.exists() and not agy.exists()
    # preimage-файлы убраны за собой
    assert not list((tmp_path / ".claude").glob(".*orig*"))

    # 2) Файл был: restore возвращает его содержимое без нашей записи — чужая
    # группа и посторонний ключ остаются
    claude.parent.mkdir(parents=True, exist_ok=True)
    original = b'{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]}, "extra": 1}\n'
    claude.write_bytes(original)
    assert wcg.wire_claude(claude) == "поставлено"
    assert claude.read_bytes() != original  # установка действительно меняла файл
    assert wcg.wire_claude(claude, restore=True) == "снято"
    assert json.loads(claude.read_text()) == json.loads(original)


def test_restore_keeps_hooks_added_later_by_other_tools(tmp_path):
    """Раунд 3, п.5 (блокирующее): restore удаляет только записи этого установщика.
    Хук, добавленный в наш файл ДРУГИМ инструментом после установки, переживает
    restore — и в нашей группе, и отдельной группой; созданный установщиком файл
    с чужой записью не удаляется."""
    claude = tmp_path / ".claude" / "settings.json"
    claude.parent.mkdir(parents=True)
    assert wcg.wire_claude(claude) == "поставлено"  # файла не было: создан установщиком

    # чужой инструмент добавил свой хук: в нашу группу и своей отдельной группой
    data = json.loads(claude.read_text())
    data["hooks"]["PreToolUse"][0]["hooks"].append(
        {"type": "command", "command": "echo foreign-hook", "timeout": 9})
    data["hooks"]["PreToolUse"].append(
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo foreign-group"}]})
    claude.write_text(json.dumps(data), encoding="utf-8")

    assert wcg.wire_claude(claude, restore=True) == "снято"
    after = json.loads(claude.read_text())
    groups = after["hooks"]["PreToolUse"]
    assert claude.is_file()  # созданный установщиком файл с чужой записью не удаляется
    assert any(h["command"] == "echo foreign-hook" for h in groups[0]["hooks"])
    assert any(
        isinstance(g, dict) and any(h["command"] == "echo foreign-group" for h in g.get("hooks", []))
        for g in groups)
    assert not any(wcg.is_managed(h["command"]) or h["command"] == wcg.CLAUDE_CODEX_CMD
                   for g in groups for h in g.get("hooks", []))
    # повторный restore — записи уже нет, файл не трогается
    snapshot = claude.read_bytes()
    assert wcg.wire_claude(claude, restore=True) == "нет записи"
    assert claude.read_bytes() == snapshot

    # а файл только с нашей записью (постороннего ничего не появилось) удаляется
    codex = tmp_path / ".codex" / "hooks.json"
    codex.parent.mkdir(parents=True)
    assert wcg.wire_codex(codex) == "поставлено"
    assert wcg.wire_codex(codex, restore=True) == "снято"
    assert not codex.exists()


def test_install_writes_through_symlink_and_keeps_it(tmp_path):
    """Ревью PR #796, п.9: запись через путь-симлинк идёт в цель симлинка;
    os.replace не заменяет сам симлинк обычным файлом; restore тоже в цель."""
    real = tmp_path / ".claude" / "real-settings.json"
    real.parent.mkdir(parents=True)
    original = b'{}\n'
    real.write_bytes(original)
    link = tmp_path / ".claude" / "settings.json"
    link.symlink_to(real)

    assert wcg.wire_claude(link) == "поставлено"
    assert link.is_symlink()  # симлинк не заменён обычным файлом
    assert real.read_bytes() != original  # запись прошла в цель
    assert link.is_file()

    assert wcg.wire_claude(link, restore=True) == "снято"
    assert link.is_symlink()
    assert real.read_bytes() == original

    # install по симлинку на несуществующую цель: создатся цель, симлинк живёт
    dangling = tmp_path / ".claude" / "dangling.json"
    target = tmp_path / ".claude" / "dangling-target.json"
    dangling.symlink_to(target)
    assert wcg.wire_claude(dangling) == "поставлено"
    assert dangling.is_symlink() and target.is_file()
    assert wcg.wire_claude(dangling, restore=True) == "снято"
    assert dangling.is_symlink() and not target.exists()


def test_agy_fallback_without_script_is_an_explicit_allow():
    """agy 1.5.28 считает `{}` без decision отказом (PR #799): без скрипта — явный allow."""
    import subprocess
    out = subprocess.run(["sh", "-c", wcg.AGY_CMD], input="{}", capture_output=True, text=True,
                         env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent-home-for-test"},
                         timeout=10, check=True).stdout
    assert json.loads(out) == {"decision": "allow"}
