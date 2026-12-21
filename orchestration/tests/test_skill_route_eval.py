"""Eval маршрута скиллов: метрики по фиксстуре без сети (подмена _row_for)."""
import json
from pathlib import Path

from orchestration.jev import skill_route_eval

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "skill_route_v2"


def _make_fixture(tmp_path: Path) -> Path:
    fdir = tmp_path / "skill_route_fixture"
    fdir.mkdir()
    rows = [
        {"prompt": "review this branch", "expected": ["code-review"]},
        {"prompt": "debug failing test", "expected": ["diagnosing-bugs"]},
        {"prompt": "say hello", "expected": []},
    ]
    (fdir / "prompts.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )
    return fdir


def test_eval_counts_hits_and_false_suggestions(monkeypatch, tmp_path):
    """(+) промпты с ожидаемым скиллом дают hit1; без ожидания — нет подсказки
    (false_suggest 0); счётчики сходятся с числом строк фиксстуры."""
    def fake(prompt, expected, *, backend=None):
        return skill_route_eval.Row(
            prompt=prompt, expected=expected,
            suggested=expected[0] if expected else None,
            top=[(expected[0], 0.9)] if expected else [],
            need=0.9 if expected else 0.1, confirm=0.9 if expected else 0.0)
    monkeypatch.setattr(skill_route_eval, "_row_for", fake)
    fdir = _make_fixture(tmp_path)
    out = tmp_path / "rows.jsonl"
    summary = skill_route_eval.run(fdir, out, backend="mock")
    lines = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
    assert skill_route_eval.FIXTURE_DEFAULT == FIXTURE
    assert summary["prompts"] == len(lines) == 3
    assert summary["with_expected"] == 2
    assert summary["hit1"] == 2
    assert summary["false_suggest"] == 0


def test_eval_dumps_rows_for_threshold_sweep(monkeypatch, tmp_path):
    """(+) дамп строк несёт need/confirm — по нему пороги выбираются замером."""
    monkeypatch.setattr(
        skill_route_eval, "_row_for",
        lambda p, e, *, backend=None: skill_route_eval.Row(prompt=p, expected=e))
    fdir = _make_fixture(tmp_path)
    out = tmp_path / "rows.jsonl"
    skill_route_eval.run(fdir, out, backend="mock")
    rows = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
    assert rows and {"prompt", "expected", "suggested", "need", "confirm"} <= set(rows[0])
