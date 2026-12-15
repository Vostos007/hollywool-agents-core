"""Owner cards use the existing private decision receiver and no model labels."""

import hashlib
import json
import re
import sys
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "decision-board"))
from board_guard import built_board_problem
from receiver import answer_data

import hw_outcome_board as board


def item(n):
    return {
        "id": f"release-{n}",
        "sha": f"{n:040x}",
        "project": "shop",
        "title": f"Change {n}",
        "artifact": "</main><script>doBadThings()</script>",
        "benefit": "Save time",
        "metric": "Waiting time",
        "risk": n < 2,
        "judge": "secret-prediction",
    }


def test_build_is_private_blind_and_deterministic(tmp_path):
    items = list(map(item, range(20)))
    dest = tmp_path / "feedback.html"
    revision = board.build(items, dest)
    assert dest.stat().st_mode & 0o777 == 0o600
    assert revision == hashlib.sha256(dest.read_bytes()).hexdigest()
    assert not built_board_problem(dest.read_bytes())
    html = dest.read_text()
    assert "secret-prediction" not in html and "<script>doBadThings()" not in html
    assert len(re.findall("<section data-q=", html)) == 5
    assert "Change 0<" in html and "Change 1<" in html
    assert board.build(items[::-1], tmp_path / "same") == revision
    with pytest.raises(FileExistsError):
        board.build(items, dest)


def test_scoped_readback_ignores_comments_and_unanswered(tmp_path):
    items = [item(1), item(2)]
    revision = board.build(items, tmp_path / "board")
    data = {
        "id": str(uuid4()),
        "revision": revision,
        "board": str(uuid4()),
        "answers": {"q1": "partial", "c1": "private", "c2": "no verdict"},
    }
    assert answer_data(data)
    payload = json.dumps({**data, "state": "pending"})
    rows = board.responses(items, payload)
    assert len(rows) == 1
    assert rows == [{"id": rows[0]["id"], "target": "release-1", "verdict": "partial"}]
    assert "private" not in str(rows)
    assert board.responses(items, payload) == rows
    with pytest.raises(ValueError):
        board.responses([{**item(1), "sha": "a" * 40}, item(2)], payload)
    with pytest.raises(ValueError):
        board.responses([item(1), {**item(2), "id": "release-1"}], payload)


@pytest.mark.parametrize(
    "answers",
    [
        '{"q2":"accept"}',
        '{"q1":"looks good"}',
        '{"q1":false}',
        '{"q1":"return","q1":"accept"}',
    ],
)
def test_bad_keys_or_verdicts_are_rejected(tmp_path, answers):
    items = [item(0)]
    revision = board.build(items, tmp_path / "board")
    payload = f'{{"id":"{uuid4()}","revision":"{revision}","answers":{answers}}}'
    with pytest.raises(ValueError):
        board.responses(items, payload)


def test_owner_can_see_targets_and_window(tmp_path):
    card = dict(
        item(0),
        direction="lower",
        threshold=2,
        guard="Load time",
        ceiling=450,
        at="2026-02-01T00:00:00Z",
        days=14,
    )
    out = tmp_path / "card"
    board.build([card], out)
    page = out.read_text()
    assert "не более 2" in page and "Load time · не более 450" in page
    assert "2026-02-01" in page and "днях — 14" in page
