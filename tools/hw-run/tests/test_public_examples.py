"""public/roster.yaml and public/models.yaml: the open copies stay in step with the private files."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import public_examples as pe  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "install"))
import roster as install_roster  # noqa: E402


def without_notes(x):
    if isinstance(x, dict):
        return {k: without_notes(v) for k, v in x.items() if k != "note"}
    if isinstance(x, list):
        return [without_notes(v) for v in x]
    return x


def test_committed_copies_are_up_to_date():
    # Fails after an edit of roster.yaml or models.yaml: run python3 tools/hw-run/public_examples.py
    assert pe.main(["--check", "--root", str(ROOT)]) == 0


@pytest.mark.parametrize("name", pe.SOURCES)
def test_copy_has_the_same_data_without_notes_and_comments(name):
    private = (ROOT / name).read_text(encoding="utf-8")
    public = (ROOT / "public" / name).read_text(encoding="utf-8")
    assert yaml.safe_load(public) == without_notes(yaml.safe_load(private))
    body = public.split("\n", 2)[2]  # after the two header lines
    assert all(pe.strip_comment(line) == line for line in body.splitlines())
    assert "note:" not in body


def test_strict_roster_parser_reads_the_copy_the_same_way():
    private = install_roster.parse_roster((ROOT / "roster.yaml").read_text(encoding="utf-8"))
    public = install_roster.parse_roster((ROOT / "public" / "roster.yaml").read_text(encoding="utf-8"))
    assert without_notes(public) == without_notes(private)


def test_hash_inside_quotes_is_kept_and_comments_go():
    text = 'models:\n  # owner said so\n  - id: a  # why\n    note: "owner quote"\n    cost: "x # y"\n'
    out = pe.public_text("roster.yaml", text)
    assert out.endswith('models:\n  - id: a\n    cost: "x # y"\n')


def test_record_opened_by_a_note_is_refused():
    with pytest.raises(SystemExit):
        pe.public_text("roster.yaml", "models:\n  - note: first\n    id: a\n")


def test_check_reports_a_stale_copy(tmp_path):
    for name in pe.SOURCES:
        (tmp_path / name).write_text("models:\n  - id: a\n", encoding="utf-8")
    assert pe.main(["--check", "--root", str(tmp_path)]) == 1
    assert pe.main(["--root", str(tmp_path)]) == 0
    assert pe.main(["--check", "--root", str(tmp_path)]) == 0


@pytest.mark.parametrize("value", ['"service (решение владельца 30.11)"', '"agreed with the Owner"'])
def test_value_with_a_remark_about_the_owner_is_refused(value):
    """agy на #865: пометка о решении владельца жила в значении и попала в открытую копию."""
    with pytest.raises(SystemExit, match="owner"):
        pe.public_text("models.yaml", f"kits:\n  a: {value}\n")


@pytest.mark.parametrize("line", ['  a: "say \\"hi\\" # not a comment"', "  a: |", "  note: >-"])
def test_escaped_quote_or_block_scalar_is_refused(line):
    """Построчная чистка точна только для простых однострочных значений."""
    with pytest.raises(SystemExit, match="plain one-line"):
        pe.public_text("roster.yaml", f"agents:\n{line}\n    text\n")
