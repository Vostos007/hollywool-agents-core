"""Family registry must retain runtime, payment and pre-launch admission guards."""
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run
from test_family_names import source, ROOT  # noqa: F401


@pytest.mark.parametrize("sort_keys", [False, True])
def test_disable_generated_model_never_overwrites_same_named_family(source, tmp_path, monkeypatch, sort_keys):
    data = yaml.safe_load((ROOT / "models.yaml").read_text())
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=sort_keys))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    registry = hw_run.model_registry()
    registry.set_enabled("auto", False, "synthetic disabled")
    updated = yaml.safe_load(path.read_text())
    assert updated["families"] == data["families"]
    assert updated["models"]["auto"]["status"] == "disabled"
    with pytest.raises(hw_run.HwRunError, match="synthetic disabled"):
        hw_run.resolve_plan("auto-cursor")


def test_latest_does_not_drop_luna_payment_guard(source, tmp_path, monkeypatch):
    data = yaml.safe_load((ROOT / "models.yaml").read_text())
    data["families"]["luna"]["latest"] = "synthetic-luna-next"
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    with pytest.raises(hw_run.HwRunError, match="платн"):
        hw_run.resolve_plan("luna-pi")
    assert hw_run.resolve_plan("luna-oc")["resolved_model_id"] == "openai/synthetic-luna-next"


def test_explicit_fast_model_cannot_skip_admission_via_alias(source):
    with pytest.raises(hw_run.HwRunError, match="--fast-ok"):
        hw_run.resolve_plan("glm-5.3", "openai/gpt-6.1-sol-fast")


def test_fast_ok_cli_is_forwarded_only_to_task(source, monkeypatch, capsys):
    called = []
    monkeypatch.setattr(hw_run, "run_task", lambda *a, **kw: called.append(kw) or {"status": "ok"})
    assert hw_run.main(["task", "--agent", "sol-oc-fst", "--fast-ok", "hi"]) == 0
    assert called[0]["fast_ok"] is True


def test_fast_recipe_exposes_only_latest_not_historical_models(source):
    block = hw_run.model_registry().family_block({"family": "terra", "cli": "opencode2", "speed": "fast"})
    assert set(block["models"]) == {block["default_model"]}
