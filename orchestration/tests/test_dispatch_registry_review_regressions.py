"""Regression coverage for runtime-specific registry and paid reviewer admission."""
from pathlib import Path

import pytest

from orchestration.jev import dispatch


@pytest.fixture
def registry(tmp_path, monkeypatch):
    path = tmp_path / "models.yaml"
    path.write_text(
        "models:\n"
        "  codex-only:\n    runtimes: [codex]\n"
        "  gpt-6.1-sol:\n    runtimes: [codex, pi, api]\n    paid_runtimes: [api]\n"
        "  paid-reviewer:\n    runtimes: [pi]\n    cost: paid\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    return path


def test_runtime_rejects_codex_only_model_on_pi(registry, monkeypatch):
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", {"agent": ("pi --model codex-only", "", None)})
    assert "pi" in dispatch._registry_gate_reason({"id": "agent"})


@pytest.mark.parametrize("runtime,refused", [("pi", False), ("api", True)])
def test_runtime_specific_payment(registry, monkeypatch, runtime, refused):
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", {"agent": (f"{runtime} --model gpt-6.1-sol", "", None)})
    reason = dispatch._registry_gate_reason({"id": "agent"})
    assert (reason is not None) is refused
    if refused:
        assert "платн" in reason


@pytest.mark.parametrize("consent,selected", [(True, "reviewer"), (False, None)])
def test_paid_reviewer_respects_brief(registry, tmp_path, monkeypatch, consent, selected):
    home = tmp_path / "home"
    home.mkdir()
    (home / "roster.yaml").write_text(
        "models:\n  - id: reviewer\n    can: [reviewer]\n    cost: cheap\n", encoding="utf-8"
    )
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", {"reviewer": ("pi --model paid-reviewer", "", None)})
    monkeypatch.setattr(dispatch.shutil, "which", lambda cli: "/test/" + cli)
    brief = "платно разрешено" if consent else "обычный наряд"
    chosen, excluded, _ = dispatch.choose_reviewer_verdict(home, "worker", brief_text=brief)
    assert chosen == selected
    if not consent:
        assert "платн" in excluded["reviewer"]
