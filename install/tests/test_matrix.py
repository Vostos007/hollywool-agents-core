from pathlib import Path

import pytest

from instructions import (MARKER_KEY, MATRIX, adapter_path, canon_path, codex_root, compose, detect,
                          effective_hash, enforce_limit, target_config, InstructionsError)

CANON_TEXT = "# CANON (1c-canonical-kernel-sentinel)\n\nОдно ядро для всех харнессов.\n"


def make_roots(tmp: Path, *, homes=(".claude", ".codex", ".config/opencode", ".zcode")):
    root = tmp / "agents-home"
    home = tmp / "user-home"
    (root / "adapters").mkdir(parents=True)
    canon_path(root).write_text(CANON_TEXT)
    for name in homes:
        (home / name).mkdir(parents=True)
    return root, home


def test_instructions_matrix_rows_match_g18():
    assert len(MATRIX) == 10
    by = {r.harness: r for r in MATRIX}
    assert set(by) == {"claude", "codex", "opencode", "gemini", "antigravity", "zcode", "hermes", "grok", "cursor", "copilot"}
    assert [r.harness for r in MATRIX if r.phase == "A"] == ["claude", "codex", "opencode", "antigravity", "zcode"]
    assert [r.harness for r in MATRIX if r.phase == "B"] == ["gemini", "hermes", "grok", "cursor", "copilot"]
    assert by["claude"].kind == "at_includes" and by["claude"].target == ".claude/CLAUDE.md"
    assert by["codex"].limit == ("bytes", 32768) and "AGENTS.override.md" in by["codex"].note
    assert by["opencode"].kind == "json_instructions" and "instructions" in by["opencode"].loader
    assert by["zcode"].target == ".zcode/AGENTS.md" and by["zcode"].phase == "A"
    for h in ("gemini", "hermes", "grok", "cursor", "copilot"):
        assert by[h].phase == "B" and by[h].kind == "phased", h
    assert by["antigravity"].detect_glob == ".gemini/antigravity*"
    assert [r.harness for r in MATRIX if r.phase == "A" and not r.verified] == ["opencode"]


def test_instructions_matrix_project_cells_g18():
    """Sol-P1: проектная половина G.18 - структурные поля всех 10 строк."""
    by = {r.harness: r for r in MATRIX}
    assert by["claude"].project_loader == "at_includes" and by["claude"].project_target == "CLAUDE.md"
    for h in ("codex", "opencode", "zcode", "hermes"):
        assert by[h].project_loader == "native" and by[h].project_target == "AGENTS.md", h
    assert by["grok"].project_loader == "native+rules-dirs" and by["grok"].project_target == "AGENTS.md"
    assert by["gemini"].project_loader == "context.fileName"
    assert by["antigravity"].project_loader == "ide-workspace-rule"
    assert by["cursor"].project_loader == "mdc" and by["cursor"].project_target == ".cursor/rules"
    assert by["copilot"].project_target == ".github/copilot-instructions.md"


def test_instructions_detect_by_home_dir(tmp_path):
    root, home = make_roots(tmp_path)
    assert {r.harness for r in detect(home)} == {"claude", "codex", "opencode", "zcode"}
    empty = tmp_path / "empty"
    empty.mkdir()
    assert detect(empty) == []


def test_instructions_detect_codex_home_resolver(tmp_path, monkeypatch):
    """Sol-P1 (CODEX_HOME): discovery и target смотрят в один каталог."""
    root, home = make_roots(tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-alt"))
    (tmp_path / "codex-alt").mkdir()
    assert "codex" in {r.harness for r in detect(home)}
    row = next(r for r in MATRIX if r.harness == "codex")
    assert str(row and codex_root(home)) == str(tmp_path / "codex-alt")


def test_instructions_detect_codex_home_with_legacy_dir(tmp_path, monkeypatch):
    """Sol-P1: при одновременно существующем старом ~/.codex контур работает только с CODEX_HOME."""
    root, home = make_roots(tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-alt"))
    (tmp_path / "codex-alt").mkdir()
    legacy = home / ".codex" / "AGENTS.md"
    legacy.write_text("# старый дом\n")
    from instructions import _target_path
    row = next(r for r in MATRIX if r.harness == "codex")
    assert str(_target_path(row, home)) == str(tmp_path / "codex-alt" / "AGENTS.md")
    assert legacy.read_text() == "# старый дом\n"  # старый дом не трогается


def test_instructions_composite_empty_delta_equals_canon(tmp_path):
    root, home = make_roots(tmp_path)
    row = next(r for r in MATRIX if r.harness == "zcode")
    payload, eff = compose(row, root)
    text = payload.decode("utf-8")
    assert text.splitlines()[0].startswith(f"<!-- {MARKER_KEY}")
    assert CANON_TEXT.rstrip("\n") in text
    assert effective_hash(CANON_TEXT.encode(), b"", target_config(row, root)) == eff


def test_instructions_hash_changes_with_target_config(tmp_path):
    root, home = make_roots(tmp_path)
    row = next(r for r in MATRIX if r.harness == "zcode")
    _, eff1 = compose(row, root)
    adapter_path(root, "zcode").write_text("## delta\n")
    _, eff2 = compose(row, root)
    assert eff1 != eff2


def test_instructions_composite_with_delta(tmp_path):
    root, home = make_roots(tmp_path)
    adapter_path(root, "codex").write_text("## Codex delta\n\nИнструменты codex.\n")
    row = next(r for r in MATRIX if r.harness == "codex")
    payload, _ = compose(row, root)
    assert "## Codex delta" in payload.decode("utf-8")
    assert payload.decode("utf-8").index("# CANON") < payload.decode("utf-8").index("## Codex delta")


def test_instructions_claude_at_includes_content(tmp_path):
    root, home = make_roots(tmp_path)
    row = next(r for r in MATRIX if r.harness == "claude")
    payload, _ = compose(row, root)
    lines = payload.decode("utf-8").splitlines()
    assert lines[0].startswith(f"<!-- {MARKER_KEY}")
    assert lines[2] == f"@{canon_path(root)}"
    assert CANON_TEXT.rstrip("\n") not in payload.decode("utf-8")


def test_instructions_cursor_mdc_frontmatter(tmp_path):
    """Исправление опечатки плана: имя есть в Step 3, проверки отсутствовали в Step 2."""
    root, home = make_roots(tmp_path)
    row = next(r for r in MATRIX if r.harness == "cursor")
    payload, _ = compose(row, root)
    assert payload.decode("utf-8").startswith("---\nalwaysApply: true\n---\n<!--")


def test_instructions_limit_refusals(tmp_path):
    root, home = make_roots(tmp_path)
    canon_path(root).write_text("b" * 33000 + "\n")
    row = next(r for r in MATRIX if r.harness == "codex")
    payload, _ = compose(row, root)
    with pytest.raises(InstructionsError):
        enforce_limit(row, payload)
