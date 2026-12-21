"""Владелец 03.10: воркер GLM — pi flash max; zcode течёт памятью и не выбирается.

Тест читает живой roster.yaml репозитория: умолчание `--worker auto` не должно
уйти обратно на zcode, а glm-pi обязан подниматься с `--thinking max`.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "install"))
from roster import parse_roster

from orchestration import launch_menu
from orchestration.jev import dispatch

import pytest

pytestmark = pytest.mark.usefixtures("self_registering_registry")

ZCODE_IDS = ("zcode-glm", "zcode-glm-flash")


def _models() -> dict:
    data = parse_roster((REPO / "roster.yaml").read_text(encoding="utf-8"))
    return {model["id"]: model for model in data["models"]}


def test_zcode_is_switched_off_in_the_roster():
    models = _models()
    for mid in ZCODE_IDS:
        assert models[mid].get("available") is False, mid


def test_auto_worker_order_starts_with_glm_pi(monkeypatch, tmp_path):
    (tmp_path / "roster.yaml").write_text((REPO / "roster.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(launch_menu, "LAUNCH", launch_menu.load_launch_menu(REPO / "roster.yaml"))
    monkeypatch.setattr(shutil, "which", lambda cli, *a, **k: f"/bin/{cli}")
    order, excluded = dispatch.available(tmp_path, "worker")
    assert order[0] == "glm-pi", order
    for mid in ZCODE_IDS:
        assert mid not in order
        client = {"zcode-glm": "zcode", "zcode-glm-flash": "zcode-glm-flash"}[mid]
        assert excluded[mid] == f"unsafe launch route: unsupported safe client: {client}"


def test_glm_pi_launch_row_comes_from_the_roster():
    command, proof, effort_flag = launch_menu.load_launch_menu(REPO / "roster.yaml")["glm-pi"]
    assert command.startswith("pi --provider zai-coding-cn --model glm-5.3")
    assert "flash" not in command
    assert proof == "glm-5.3"
    assert effort_flag == "--thinking {effort}"


def test_bare_pi_panel_menu_row_is_the_free_glm_route():
    """(+): имя pi в меню панели — бесплатный glm-5.3 (маршрут glm-pi), не платный deepseek.

    Экономный режим 09.11: все маршруты имени pi — один вид; платный DeepSeek —
    только явный id ds-flash-pi (ревью Codex, P2).
    """
    command, proof, effort_flag = launch_menu.load_launch_menu(REPO / "roster.yaml")["pi"]
    assert command.startswith("pi --provider zai-coding-cn --model glm-5.3")
    assert "deepseek" not in command
    assert proof == "glm-5.3"
    assert effort_flag == "--thinking {effort}"


def test_bare_pi_is_a_jev_worker_without_paid_allowance(monkeypatch, tmp_path):
    """(+): Jev допускает pi воркером без слова «платно разрешено» — маршрут не paid/deepseek."""
    roster = REPO / "roster.yaml"
    (tmp_path / "roster.yaml").write_text(roster.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(launch_menu, "LAUNCH", launch_menu.load_launch_menu(roster))
    monkeypatch.setattr(shutil, "which", lambda cli, *a, **k: f"/bin/{cli}")
    assert _models()["pi"].get("cost") != "paid"
    order, excluded = dispatch.available(tmp_path, "worker", brief_text="наряд без платного слова")
    assert "pi" in order, excluded.get("pi")
