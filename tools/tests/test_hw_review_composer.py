"""Composer is an author family. The observed Cursor name is the proof, not the requested id."""
import json
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TOOLS / "hw-run"))
import hw_review  # noqa: E402
import hw_review_runtime  # noqa: E402
import hw_scores  # noqa: E402

HEAD = "a" * 40
JOB = "job-20260101T000000-000001"


def _job(root: Path, observed: str, *, agent: str = "composer-cursor",
         model: str = "composer-2.5") -> None:
    job = root / JOB
    job.mkdir(mode=0o700)
    receipt = {
        "mode": "implementation",
        "status": "ok",
        "agent": agent,
        "resolved_model_id": model,
        "model_key": model,
        "head_end": HEAD,
        "runtime_proof": {"observed_model": observed},
    }
    (job / "result.json").write_text(json.dumps(receipt))


def test_authors_resolve_the_observed_composer_display_name(tmp_path, monkeypatch):
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path))
    _job(tmp_path, "Composer 2.5")
    assert hw_review_runtime.authors([JOB])[0]["families"] == ["composer"]


@pytest.mark.parametrize("observed", ["Composer 9.9", "Composer 2.5 (current)", "Composer"])
def test_authors_refuse_an_unknown_composer_display_name(tmp_path, monkeypatch, observed):
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path))
    _job(tmp_path, observed)
    with pytest.raises(ValueError, match="unrecognized author vendor family"):
        hw_review_runtime.authors([JOB])


def test_authors_resolve_the_observed_grok_high_display_name(tmp_path, monkeypatch):
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path))
    _job(tmp_path, "Grok 4.7 256K High", agent="grok-cursor", model="grok-4.7-high")
    assert hw_review_runtime.authors([JOB])[0]["families"] == ["grok"]


def test_authors_resolve_the_short_grok_high_display_name(tmp_path, monkeypatch):
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path))
    _job(tmp_path, "Grok 4.7 High", agent="grok-cursor", model="grok-4.7-high")
    assert hw_review_runtime.authors([JOB])[0]["families"] == ["grok"]


@pytest.mark.parametrize("observed", ["Grok 4.7 high", "Grok 4.7 High ", "Grok 4.7"])
def test_authors_refuse_a_near_grok_high_display_name(tmp_path, monkeypatch, observed):
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path))
    _job(tmp_path, observed, agent="grok-cursor", model="grok-4.7-high")
    with pytest.raises(ValueError, match="unrecognized author vendor family"):
        hw_review_runtime.authors([JOB])


def test_authors_refuse_an_unknown_grok_display_name(tmp_path, monkeypatch):
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path))
    _job(tmp_path, "Grok 4.7 256K Ultra", agent="grok-cursor", model="grok-4.7-high")
    with pytest.raises(ValueError, match="unrecognized author vendor family"):
        hw_review_runtime.authors([JOB])


def test_review_context_accepts_composer_and_refuses_auto(tmp_path):
    accepted = hw_review.review_context(tmp_path, HEAD, author_families=["composer"])
    assert accepted["author_families"] == ["composer"]
    with pytest.raises(hw_review.ReviewError, match="author-family"):
        hw_review.review_context(tmp_path, HEAD, author_families=["auto"])


def test_exact_reviewer_refuses_a_composer_route_and_admits_codex():
    assert "composer" in hw_scores.review_author_vendors()
    assert "auto" not in hw_scores.review_author_vendors()
    hw_scores.check_exact_reviewer(
        {"agent": "sol-pi", "cli": "pi", "resolved_model_id": "gpt-6.2-sol"},
        ["composer"], [], False)
    with pytest.raises(hw_scores.ScoresError, match="same vendor family"):
        hw_scores.check_exact_reviewer(
            {"agent": "composer-cursor", "cli": "cursor-agent", "resolved_model_id": "composer-2.5"},
            ["composer"], [], False)
