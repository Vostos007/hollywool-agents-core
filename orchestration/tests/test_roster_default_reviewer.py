"""Наряд agents-model-dossier.

Умолчаний нет, только приоритеты: ``priority.<роль>`` — место в порядке
предпочтения проверяющих/воркеров (1 = первый, затем cost). Недоступная модель
отфильтрована до сортировки — приоритет весом-подменой не служит. Ключи
``default_worker`` / ``default_reviewer`` — отказ загрузчика реестра
(«use priority»). Фикстура — по форме живого roster.yaml (подмножество
записей), всё без сети.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "install"))
from roster import RosterError, parse_roster

from orchestration.jev import dispatch

pytestmark = pytest.mark.usefixtures("self_registering_registry")

# Живой реестр по форме: те же ключи и порядок, подмножество моделей.
ROSTER = """\
models:
  - id: glm-5.3
    can: [worker, reviewer]
    cost: cheap
    priority: {worker: 2, reviewer: 3}
    launch: opencode -m zai-coding-plan/glm-5.3
    proof: glm-5.3
    effort_flag: --variant {effort}
  - id: glm-flash
    can: [worker]
    cost: cheap
    priority: {worker: 1}
    launch: opencode -m zai-coding-plan/glm-5.3-flash
    proof: glm-5.3-flash
    effort_flag: --variant {effort}
  - id: agy
    can: [worker, reviewer]
    cost: cheap
    priority: {reviewer: 1, worker: 5}
    launch: agy --model gemini-3.8-flash-high
    proof: gemini-3.8-flash
  - id: luna
    can: [worker]
    cost: cheap
    priority: {worker: 3}
    launch: opencode -m openai/gpt-5.6-luna
    proof: gpt-5.6-luna
    effort_flag: --variant {effort}
  - id: terra
    can: [worker]
    cost: mid
    launch: pi --provider openai-codex --model gpt-5.6-terra
    proof: gpt-5.6-terra
    effort_flag: --thinking {effort}
  - id: pi
    can: [worker, reviewer]
    cost: paid
    launch: pi --provider deepseek --model deepseek-flash
    proof: deepseek-flash
    effort_flag: --thinking {effort}
  - id: sonnet
    can: [reviewer]
    cost: mid
    priority: {reviewer: 4}
    launch: claude --model sonnet
    proof: sonnet-5
  - id: grok
    can: [reviewer]
    cost: mid
    priority: {reviewer: 2}
    launch: cursor-agent --model grok-4.7-high --mode ask
    proof: "Grok \\\\S+ \\\\("
"""

LAUNCH_FAKE = {
    "glm-5.3": ("opencode -m zai-coding-plan/glm-5.3", "glm-5.3", "--variant {effort}"),
    "glm-flash": ("opencode -m zai-coding-plan/glm-5.3-flash", "glm-5.3-flash", "--variant {effort}"),
    "agy": ("agy --model gemini-3.8-flash-high", "gemini-3.8-flash", None),
    "luna": ("opencode -m openai/gpt-5.6-luna", "gpt-5.6-luna", "--variant {effort}"),
    "terra": ("pi --provider openai-codex --model gpt-5.6-terra", "gpt-5.6-terra", "--thinking {effort}"),
    "pi": ("pi --provider deepseek --model deepseek-flash", "deepseek-flash", "--thinking {effort}"),
    "sonnet": ("claude --model sonnet", "sonnet-5", None),
    "grok": ("cursor-agent --model grok-4.7-high --mode ask", "Grok \\S+ \\(", None),
}


@pytest.fixture(autouse=True)
def _durable_state_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path.parent / (tmp_path.name + "-xdg")))
    monkeypatch.delenv("LANE_STATE_HOME", raising=False)


def _home(tmp_path: Path, roster: str = ROSTER) -> Path:
    home = tmp_path / "home"
    (home / "install").mkdir(parents=True)
    shutil.copy(REPO / "install" / "roster.py", home / "install" / "roster.py")
    (home / "roster.yaml").write_text(roster, encoding="utf-8")
    return home


def _bin(tmp_path: Path, names: tuple[str, ...] = ("opencode", "agy", "cursor-agent", "pi", "claude")) -> Path:
    bin_dir = tmp_path / ("bin-" + ("-".join(names) or "none"))
    bin_dir.mkdir(exist_ok=True)
    for name in names:
        script = bin_dir / name
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    return bin_dir


def test_reviewer_priority_orders_agy_first(tmp_path, monkeypatch):
    """(a) приоритеты проверяющих: agy (1), grok (2), glm-5.3 (3), sonnet (4)."""
    monkeypatch.setenv("PATH", str(_bin(tmp_path)))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(LAUNCH_FAKE))
    ids, excluded = dispatch.available(_home(tmp_path), "reviewer")
    assert ids == ["agy", "grok", "glm-5.3", "sonnet", "pi"], (ids, excluded)
    assert excluded == {}


def test_limited_priority_model_is_not_fallback(tmp_path, monkeypatch):
    """(b) agy под лимитом: приоритет не тянет недоступную — первый следующий
    по порядку (grok), agy в excluded с причиной."""
    monkeypatch.setenv("PATH", str(_bin(tmp_path)))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(LAUNCH_FAKE))
    home = _home(tmp_path)
    dispatch.mark(home, "agy", "2999-01-01T10:00:00+00:00")
    ids, excluded = dispatch.available(home, "reviewer")
    assert ids[0] == "grok", (ids, excluded)
    assert "agy" not in ids
    assert "лимит до" in excluded["agy"]


def test_worker_order_from_priorities(tmp_path, monkeypatch):
    """(c) приоритеты воркеров начинаются glm-flash (1), glm-5.3 (2), luna (3),
    agy (5) — до бесприоритетных terra/pi, которые идут по стоимости."""
    monkeypatch.setenv("PATH", str(_bin(tmp_path)))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(LAUNCH_FAKE))
    ids, excluded = dispatch.available(_home(tmp_path), "worker")
    assert ids[:3] == ["glm-flash", "glm-5.3", "luna"], (ids, excluded)
    assert ids == ["glm-flash", "glm-5.3", "luna", "agy", "terra", "pi"], (ids, excluded)
    assert excluded == {}


@pytest.mark.parametrize("key", ["default_worker", "default_reviewer"])
def test_roster_forbids_default_keys(key):
    """(d) default_worker / default_reviewer — отказ загрузчика с «use priority»."""
    with pytest.raises(RosterError) as exc:
        parse_roster(
            "models:\n"
            "  - id: glm-flash\n"
            "    can: [worker]\n"
            "    cost: cheap\n"
            f"    {key}: true\n"
        )
    assert f"{key} is forbidden" in str(exc.value)
    assert "use priority" in str(exc.value)


def test_roster_rejects_malformed_priority():
    """(e) нечисловой priority.<роль> — отказ парсера реестра."""
    with pytest.raises(RosterError) as exc:
        parse_roster(
            "models:\n"
            "  - id: glm-flash\n"
            "    can: [worker]\n"
            "    cost: cheap\n"
            "    priority: {worker: low}\n"
        )
    assert "priority.worker" in str(exc.value)
