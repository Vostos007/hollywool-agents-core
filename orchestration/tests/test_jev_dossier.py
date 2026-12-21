"""Досье моделей: загрузчик, валидация id, 60-дневная усталость, peak_now.

Наряд agents-model-dossier. Всё без сети, время — фиксированное.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

from orchestration.jev import client, dispatch, dossier

pytestmark = pytest.mark.usefixtures("self_registering_registry")

ROSTER = """\
models:
  - id: glm-flash
    can: [worker]
    cost: cheap
    priority: {worker: 1}
    launch: opencode -m zai/glm-flash
    proof: glm-flash
  - id: grok
    can: [reviewer]
    cost: mid
    priority: {reviewer: 2}
    launch: cursor-agent --model grok
    proof: 'Grok \\S+ \\('
  - id: agy
    can: [worker, reviewer]
    cost: cheap
    priority: {reviewer: 1, worker: 5}
    launch: agy --model gemini
    proof: gemini-3.8-flash
"""


def _dossier_entry(model_id: str, *, date: str, extra: str = "") -> str:
    return (
        f"  - id: {model_id}\n"
        f"    provider: opencode\n"
        f"    reasoning: {{min: none, max: max, typical: low}}\n"
        f"    peak_window: {{tz: Europe/Paris, from: \"08:00\", to: \"12:00\", cost_factor: 3}}\n"
        f"    strengths: [механический Python]\n"
        f"    weaknesses: [замолкает без строки]\n"
        f"    fit: [тесты, фикстуры]\n"
        f"    not_for: [деньги]\n"
        f"    evidence:\n"
        f"      - {{date: \"{date}\", source: own, text: \"прогон полосы\", lane: \"lane-{model_id}\"}}\n"
        f"    updated: \"{date}\"\n"
        f"{extra}"
    )


def _home(tmp_path: Path, models: list[str]) -> Path:
    home = tmp_path / "home"
    (home / "install").mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO / "install" / "roster.py", home / "install" / "roster.py")
    (home / "roster.yaml").write_text(ROSTER, encoding="utf-8")
    body = "models:\n" + "".join(models)
    target = home / dossier.DOSSIER_RELATIVE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    return home


def test_load_returns_entries_for_all_roster_ids(tmp_path):
    home = _home(tmp_path, [
        _dossier_entry("glm-flash", date="2026-09-20"),
        _dossier_entry("grok", date="2026-09-21"),
    ])
    entries = dossier.load(home, now=datetime(2026, 9, 22, tzinfo=timezone.utc))
    assert set(entries) == {"glm-flash", "grok"}
    assert entries["glm-flash"].provider == "opencode"
    assert entries["glm-flash"].fit == ["тесты", "фикстуры"]
    assert entries["glm-flash"].not_for == ["деньги"]
    assert len(entries["glm-flash"].fit) == 2
    assert all(not row.stale for row in entries["glm-flash"].evidence)


def test_load_rejects_unknown_id(tmp_path):
    home = _home(tmp_path, [_dossier_entry("ghost", date="2026-09-20")])
    with pytest.raises(dossier.DossierError) as exc:
        dossier.load(home)
    assert "неизвестный" in str(exc.value)
    assert "ghost" in str(exc.value)


def test_evidence_older_than_60_days_is_stale(tmp_path):
    now = datetime(2026, 9, 22, tzinfo=timezone.utc)
    home = _home(tmp_path, [
        _dossier_entry("glm-flash", date="2020-01-01"),
    ])
    entries = dossier.load(home, now=now)
    assert entries["glm-flash"].evidence[0].stale is True
    assert entries["glm-flash"].stale is True

    home2 = _home(tmp_path, [_dossier_entry("grok", date="2026-09-01")])
    entries2 = dossier.load(home2, now=now)
    assert entries2["grok"].evidence[0].stale is False
    assert entries2["grok"].stale is False


def test_peak_now_with_fixed_clock():
    entry = dossier.Entry(
        id="glm-flash", provider="opencode",
        peak_window={"tz": "Europe/Paris", "from": "08:00", "to": "12:00", "cost_factor": 3},
    )
    inside = datetime(2026, 9, 22, 7, 0, tzinfo=timezone.utc)   # 09:00 Paris (CEST)
    before = datetime(2026, 9, 22, 5, 30, tzinfo=timezone.utc)  # 07:30 Paris
    after = datetime(2026, 9, 22, 11, 0, tzinfo=timezone.utc)   # 13:00 Paris
    assert dossier.peak_now(entry, inside) == 3
    assert dossier.peak_now(entry, before) is None
    assert dossier.peak_now(entry, after) is None
    plain = dossier.Entry(id="grok", provider="grok", peak_window=None)
    assert dossier.peak_now(plain, inside) is None


def test_cli_stale_is_rc0_and_lists_only_stale(tmp_path):
    home = _home(tmp_path, [
        _dossier_entry("glm-flash", date="2020-01-01"),
        _dossier_entry("grok", date=datetime.now(timezone.utc).date().isoformat()),  # the CLI reads the real clock
    ])
    done = subprocess.run(
        [sys.executable, "-m", "orchestration.jev.dossier", "--home", str(home), "--stale"],
        capture_output=True, text=True, cwd=str(REPO), check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "glm-flash" in done.stdout
    assert "grok" not in done.stdout


# --- Objective 3: Jev видит досье (меню, state, peak) -------------------------

DISPATCH_ROSTER = """\
models:
  - id: glm-flash
    can: [worker]
    cost: cheap
    priority: {worker: 1}
    launch: opencode -m zai/glm-flash
    proof: glm-flash
  - id: terra
    can: [worker]
    cost: mid
    launch: pi --provider openai-codex --model gpt-5.6-terra
    proof: gpt-5.6-terra
"""

DISPATCH_DOSSIER = """\
models:
  - id: glm-flash
    provider: opencode
    reasoning: {min: none, max: max, typical: low}
    peak_window: {tz: Europe/Paris, from: "08:00", to: "12:00", cost_factor: 3}
    strengths: [механический Python]
    weaknesses: [замолкает без строки]
    fit: [тесты, фикстуры]
    not_for: []
    evidence:
      - {date: "2026-09-21", source: own, text: "сдал полосу", lane: "x"}
    updated: "2026-09-21"
  - id: terra
    provider: codex
    reasoning: {min: none, max: max, typical: medium}
    strengths: [сквозные фичи]
    weaknesses: [встаёт на low]
    fit: [большие фичи]
    not_for: [деньги]
    evidence:
      - {date: "2026-09-21", source: own, text: "сдал полосу", lane: "y"}
    updated: "2026-09-21"
"""

DISPATCH_LAUNCH = {
    "glm-flash": ("opencode -m zai/glm-flash", "glm-flash", None),
    "terra": ("pi --provider openai-codex --model gpt-5.6-terra", "gpt-5.6-terra", None),
}


def _dispatch_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / "install").mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO / "install" / "roster.py", home / "install" / "roster.py")
    (home / "roster.yaml").write_text(DISPATCH_ROSTER, encoding="utf-8")
    target = home / dossier.DOSSIER_RELATIVE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(DISPATCH_DOSSIER, encoding="utf-8")
    return home


def _dispatch_path(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("opencode", "pi"):
        exe = bin_dir / name
        exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        exe.chmod(0o755)
    return bin_dir


def test_menu_excludes_model_whose_not_for_matches_task_type(tmp_path, monkeypatch):
    """Тип задачи «деньги» исключает terra (not_for досье) до вопроса Jev."""
    home = _dispatch_home(tmp_path)
    monkeypatch.setenv("PATH", str(_dispatch_path(tmp_path)))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(DISPATCH_LAUNCH))
    options, excluded = dispatch.menu("Task type: деньги\n\nмелкая правка", home=home)
    assert "glm-flash" in options
    assert "terra" not in options
    assert excluded["terra"].startswith("досье not_for")


def test_menu_keeps_model_when_task_type_does_not_match(tmp_path, monkeypatch):
    home = _dispatch_home(tmp_path)
    monkeypatch.setenv("PATH", str(_dispatch_path(tmp_path)))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(DISPATCH_LAUNCH))
    options, excluded = dispatch.menu("Task type: тесты\n\nмелкая правка", home=home)
    assert set(options) == {"glm-flash", "terra"}
    assert excluded == {}


def test_local_dispatch_uses_dossier_without_external_transmission(tmp_path, monkeypatch):
    home = _dispatch_home(tmp_path)
    monkeypatch.setenv("PATH", str(_dispatch_path(tmp_path)))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(DISPATCH_LAUNCH))
    seen = []

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        seen.append(state)
        return ({"dispatch": {"type": "choice", "choice": "glm-flash",
                              "probabilities": {"glm-flash": 0.9, "terra": 0.1}}},
                {"input_tokens": 10, "cost": 0.0})

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    verdict = dispatch.dispatch("Task type: тесты\n\nмелкая правка", home=home)
    assert verdict.worker == "glm-flash"
    assert seen == [] and verdict.model_call is False
    block = dispatch._dossier_block(home, ["glm-flash"])
    assert "Модели (досье):" in block
    assert "glm-flash · w1 ·" in block
    assert "not_for:" in block
    assert "2026-09-21" in block


def test_dossier_block_shows_peak_inside_window(tmp_path):
    home = _dispatch_home(tmp_path)
    inside = datetime(2026, 9, 22, 7, 0, tzinfo=timezone.utc)   # 09:00 Paris
    outside = datetime(2026, 9, 22, 11, 0, tzinfo=timezone.utc)  # 13:00 Paris
    assert "peak ×3" in dispatch._dossier_block(home, ["glm-flash"], now=inside)
    assert "peak ×3" not in dispatch._dossier_block(home, ["glm-flash"], now=outside)
