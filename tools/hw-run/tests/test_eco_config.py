"""Экономный режим (замер 09.11: 59 % цены — перечитывание контекта, p50 221k на вызов).

Три контракта источника: сжатие контекста стоит на 400000 (решение владельца 10.11), воркер glm-pi поднимается
на glm-5.3 (семейство glm в models.yaml), голый алиас pi ведёт на дешёвого glm-pi,
а не на агента с пометкой paid.
"""
import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(ROOT / "models.yaml"))


def _roster() -> dict:
    return yaml.safe_load((ROOT / "roster.yaml").read_text(encoding="utf-8"))


def test_source_declares_autocompact_window_400000():
    data = json.loads((ROOT / "templates" / "settings.hooks.json").read_text(encoding="utf-8"))
    assert data["autoCompactWindow"] == 400000


def test_glm_pi_launches_glm_53(source):
    entry = next(m for m in _roster()["models"] if m.get("id") == "glm-pi")
    assert entry["launch"] == "pi --provider zai-coding-cn --model glm-5.3"
    assert entry["proof"] == "glm-5.3"
    plan = hw_run.resolve_plan("glm-pi")
    assert plan["resolved_model_id"] == "glm-5.3"
    argv = hw_run.argv_for(plan, "hi")
    assert argv[argv.index("--model") + 1] == "glm-5.3"


def test_bare_pi_alias_resolves_to_glm_pi_and_not_to_a_paid_agent(source):
    roster = _roster()
    assert roster["hw_run_aliases"]["pi"] == "glm-pi"
    by_id = {m["id"]: m for m in roster["models"]}
    assert by_id["glm-pi"].get("cost") != "paid"
    plan = hw_run.resolve_plan("pi")
    assert plan["resolved_model_id"] == "glm-5.3"
    assert hw_run.argv_for(plan, "hi")[hw_run.argv_for(plan, "hi").index("--model") + 1] == "glm-5.3"


def test_task_plan_refuses_paid_agent_without_consent(source, monkeypatch):
    """Путь из ревью: не только разбор плана, а сам план задачи не проводит платного агента
    без согласия. Согласие — существующий механизм реестра (allow_paid), hw-run его не
    передаёт; замена по квоте отключена, чтобы проверка не зависела от состояния машины."""
    monkeypatch.setattr(hw_run.hw_limits, "reason", lambda *a, **k: None)
    with pytest.raises(hw_run.HwRunError, match="платно разрешено"):
        hw_run._task_plan('ds-flash-pi', None, None, 'task', 'implementation', False)
    reg = hw_run.model_registry()
    reg.check("deepseek-flash", "pi", allow_paid=True)  # с согласием реестр пускает
    free = hw_run._task_plan('ds-flash-free-oc', None, None, 'task', 'implementation', False)
    assert free['resolved_model_id'] == 'opencode/deepseek-v4.1-flash-free'
    glm = hw_run._task_plan('glm-pi', None, None, 'task', 'implementation', False)
    assert glm['resolved_model_id'] == 'glm-5.3'


def test_paid_deepseek_needs_owner_consent(source):
    """Платный deepseek — только с согласия владельца: без него hw-run отказывает с понятной
    причиной, существующий механизм согласия (allow_paid в реестре, слово «платно разрешено»)
    маршрут открывает. Бесплатный маршрут opencode не задет."""
    entry = next(m for m in _roster()["models"] if m.get("id") == "ds-flash-pi")
    assert entry["cost"] == "paid"  # пометка в ростере
    registry = yaml.safe_load((ROOT / "models.yaml").read_text(encoding="utf-8"))
    assert registry["models"]["deepseek-flash"].get("cost") == "paid"  # и в реестре моделей
    with pytest.raises(hw_run.HwRunError, match="платно разрешено"):
        hw_run.resolve_plan("ds-flash-pi")  # без согласия — отказ с понятной причиной
    reg = hw_run.model_registry()
    assert reg.money_refusal("deepseek-flash", reg.find("deepseek-flash"),
                             allow_paid=True, runtime="pi") is None
    reg.check("deepseek-flash", "pi", allow_paid=True)  # с согласием — запускается
    free = hw_run.resolve_plan("ds-flash-free-oc")
    assert free["resolved_model_id"] == "opencode/deepseek-v4.1-flash-free"
