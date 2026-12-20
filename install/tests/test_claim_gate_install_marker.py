"""Regression tests for precise ownership of installed claim gate hooks."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wire_claim_gate as wcg


def hook(command):
    return {"type": "command", "command": command, "timeout": 5}


def group(*hooks):
    return {"matcher": "Agent|Task|SendMessage|Workflow", "hooks": list(hooks)}


def load(path):
    return json.loads(path.read_text())


def save(path, data):
    path.write_text(json.dumps(data))


@pytest.mark.parametrize("case", ["subset", "neighbor", "foreign_copy"])
def test_restore_exact_marker_despite_other_groups(tmp_path, case):
    path = tmp_path / "settings.json"
    a, b, c = map(hook, ("a", "b", "c"))
    groups = [group(a, b), group(a)] if case == "subset" else [group(a)]
    if case == "foreign_copy":
        groups.append(group(b))
    save(path, {"hooks": {"PreToolUse": groups}})
    assert wcg.wire_claude(path) == "поставлено"
    data = load(path)
    groups = data["hooks"]["PreToolUse"]
    marked = groups[0]["hooks"][-1]["command"]
    assert marked.startswith("HW_CLAIM_GATE_INSTALL=")
    if case == "neighbor":
        groups.append(group(b))
    elif case == "foreign_copy":
        groups[0]["hooks"][0] = c
        groups[1]["hooks"] = [a, hook(wcg.CLAUDE_CODEX_CMD)]
    expected = json.loads(json.dumps(data))
    expected["hooks"]["PreToolUse"][0]["hooks"].pop()
    save(path, data)
    assert wcg.wire_claude(path, restore=True) == "снято"
    assert load(path) == expected


@pytest.mark.parametrize("mutation", ["duplicate", "deleted"])
def test_restore_refuses_missing_or_duplicated_marker(tmp_path, mutation):
    path = tmp_path / "settings.json"
    assert wcg.wire_claude(path) == "поставлено"
    data = load(path)
    hooks = data["hooks"]["PreToolUse"][0]["hooks"]
    if mutation == "duplicate":
        hooks.append(dict(hooks[0]))
    else:
        hooks.clear()
    save(path, data)
    before = path.read_bytes()
    assert wcg.wire_claude(path, restore=True) not in ("снято", "нет записи")
    assert path.read_bytes() == before


def test_lost_state_with_marked_entry_is_not_reported_missing_nor_duplicated(tmp_path):
    """Ревью #796 (Gemini, заметка): файл состояния пропал, помеченная запись осталась."""
    path = tmp_path / "settings.json"
    assert wcg.wire_claude(path) == "поставлено"
    for state in tmp_path.glob(".*claim-gate-state"):
        state.unlink()
    before = path.read_text()
    assert wcg.wire_claude(path, restore=True) == "не подтверждено"
    assert wcg.wire_claude(path) == "уже стоит"
    assert path.read_text() == before


def test_codex_copy_in_a_later_group_without_matcher_is_not_duplicated(tmp_path):
    """Ревью #796 (Gemini, заметка): первая группа с matcher, копия гейта — во второй без него."""
    path = tmp_path / "hooks.json"
    original = {"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo keep"}]},
        {"hooks": [{"type": "command", "command": wcg.CLAUDE_CODEX_CMD}]}]}}
    path.write_text(json.dumps(original))
    assert wcg.wire_codex(path) == "уже стоит"
    assert json.loads(path.read_text()) == original
