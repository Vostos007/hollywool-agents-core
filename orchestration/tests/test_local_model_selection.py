"""Local dispatch contract: synthetic roster, no model/network/credential calls."""
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from orchestration.jev import dispatch, registry

pytestmark = pytest.mark.usefixtures("self_registering_registry")

@pytest.fixture
def local(monkeypatch, tmp_path):
    models = [
        dict(id="glm", can=["worker"], cost="cheap", priority={"worker": 1}),
        dict(id="haiku", can=["worker"], cost="cheap", priority={"worker": 2}),
        dict(id="sol", can=["worker", "reviewer"], cost="mid", priority={"worker": 3, "reviewer": 1}),
        dict(id="gemini", can=["worker", "reviewer"], cost="cheap", priority={"worker": 4, "reviewer": 2}),
    ]
    monkeypatch.setattr(dispatch, "_roster_models", lambda home: models)
    monkeypatch.setattr(dispatch, "_limits", lambda home: {})
    monkeypatch.setattr(dispatch, "_dossier_entries", lambda home: {})
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", {m["id"]: ("claude --model " + m["id"], "proof", None) for m in models})
    monkeypatch.setattr(dispatch.launch_menu, "launch_policy_issues", lambda command: (), raising=False)
    monkeypatch.setattr(dispatch.shutil, "which", lambda cli: "/bin/" + cli)
    never = Mock(side_effect=AssertionError("remote selection/credential access forbidden"))
    monkeypatch.setattr(registry, "ask", never)
    monkeypatch.setattr(dispatch.keyed, "reexec_with_key", never)
    monkeypatch.setattr(dispatch.keyed, "has_key", never)
    monkeypatch.setenv("JEV_BACKEND", "real")
    monkeypatch.setenv("JEV_PI", "off")
    return tmp_path, models, never

def test_synthetic_registry_tracks_each_runtime(monkeypatch):
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", {
        "synthetic": ("claude --model shared-model", "proof", None),
    })
    model = {"id": "synthetic", "hw_run": {"cli": "pi", "default_model": "shared-model"}}
    assert dispatch._registry_gate_reason(model) is None
    assert set(dispatch._model_registry().runtimes("shared-model")) == {"claude", "pi"}


def test_default_selection_is_local_even_with_legacy_real_environment(local):
    home, models, never = local
    v = dispatch.dispatch("small patch", home=home)
    assert v.worker == "glm" and not v.model_call and not v.degraded
    assert v.probabilities == {} and v.cost_usd == 0
    assert "local" in v.reason
    never.assert_not_called()

def test_task_fit_precedes_legacy_model_priority(local, monkeypatch):
    home, _, _ = local
    monkeypatch.setattr(dispatch, "_dossier_entries", lambda h: {"gemini": SimpleNamespace(fit=["reconciliation"], not_for=[], stale=False)})
    assert dispatch.dispatch("Task type: reconciliation", home=home).worker == "gemini"

def test_economics_before_priority_for_equally_suitable_models(local):
    home, models, _ = local
    models[0]["cost"] = "expensive"
    assert dispatch.dispatch("small patch", home=home).worker == "haiku"

def test_invalid_safe_route_selects_allowed_alternative(local, monkeypatch):
    home, _, _ = local
    monkeypatch.setattr(dispatch.launch_menu, "launch_policy_issues", lambda command: ("unsafe mode",) if command.endswith("glm") else ())
    v = dispatch.dispatch("small", home=home)
    assert v.worker == "haiku" and "unsafe mode" in v.excluded["glm"]

def test_paid_and_unavailable_excluded(local):
    home, models, _ = local
    models[0]["cost"] = "paid"
    models[1]["available"] = False
    v = dispatch.dispatch("small", home=home)
    assert v.worker == "gemini" and "glm" in v.excluded and "haiku" in v.excluded

def test_dossier_not_for_cannot_be_overridden_by_fit(local, monkeypatch):
    home, _, _ = local
    monkeypatch.setattr(dispatch, "_dossier_entries", lambda h: {"glm": SimpleNamespace(fit=["security"], not_for=["security"], stale=False)})
    assert dispatch.dispatch("Task type: security", home=home).worker != "glm"

def test_external_backend_explicitly_refused(local):
    home, _, never = local
    v = dispatch.dispatch("small", home=home, backend="real")
    assert v.worker is None and "external selection disabled" in v.reason
    never.assert_not_called()

def test_keyed_compatibility_has_no_credential_path(local):
    home, _, never = local
    brief = home / "brief.md"; brief.write_text("small")
    assert dispatch.dispatch_keyed(brief, home=home).worker == "glm"
    never.assert_not_called()

def test_reviewer_independent_and_local(local):
    home, _, never = local
    reviewer, excluded, verdict = dispatch.choose_reviewer_verdict(home, "sol", brief_text="small")
    assert reviewer == "gemini" and "sol" in excluded
    never.assert_not_called()

def test_supplied_options_cannot_admit_unknown_model(local):
    home, _, _ = local
    v = dispatch.dispatch("small", home=home, options={"unregistered": "cheap"})
    assert v.worker is None and "unregistered" in v.excluded

def test_stale_fit_is_not_evidence(local, monkeypatch):
    home, _, _ = local
    monkeypatch.setattr(dispatch, "_dossier_entries", lambda h: {"sol": SimpleNamespace(fit=["architecture"], not_for=[], stale=True)})
    assert dispatch.dispatch("Task type: architecture", home=home).worker == "glm"

@pytest.mark.parametrize("field,value", [("available", False), ("deprecated", True), ("cost", "paid")])
def test_explicit_worker_cannot_bypass_eligibility(local, monkeypatch, field, value):
    home, models, never = local
    models[0][field] = value
    brief=home/"brief.md"; brief.write_text("small")
    monkeypatch.setattr(dispatch, "_registered_reason", lambda *a: None)
    monkeypatch.setattr(dispatch, "_persist", lambda d,p: d)
    d=dispatch.admit(brief, requested_worker="glm", context={"project":home,"home":home})
    assert not d.admitted and d.worker == "glm"
    never.assert_not_called()

def test_explicit_reviewer_cannot_bypass_cost_or_independence(local, monkeypatch):
    home, models, never = local
    brief=home/"brief.md"; brief.write_text("small")
    monkeypatch.setattr(dispatch, "_registered_reason", lambda *a: None)
    monkeypatch.setattr(dispatch, "_persist", lambda d,p: d)
    models[2]["cost"]="paid"
    d=dispatch.admit_keyed(brief, requested_worker="glm", requested_reviewer="sol", context={"project":home,"home":home})
    assert not d.admitted and "paid" in d.reason
    models[0]["can"].append("reviewer")
    d=dispatch.admit(brief, requested_worker="glm", requested_reviewer="glm", context={"project":home,"home":home})
    assert not d.admitted and "independence" in d.reason
    never.assert_not_called()

def test_live_limit_selects_next_eligible(local, monkeypatch):
    from datetime import datetime, timedelta, timezone
    home, _, _ = local
    monkeypatch.setattr(dispatch, "_limits", lambda h: {"glm":{"until":(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()}})
    v=dispatch.dispatch("small", home=home)
    assert v.worker=="haiku" and "glm" in v.excluded

@pytest.mark.parametrize("model_id,task_type", [("glm","code"),("haiku","documentation"),("sol","architecture"),("gemini","reconciliation")])
def test_each_synthetic_eligible_model_selected_by_fit_not_requested_name(local, monkeypatch, model_id, task_type):
    home, _, _=local
    fits={"glm":"code","haiku":"documentation","sol":"architecture","gemini":"reconciliation"}
    monkeypatch.setattr(dispatch,"_dossier_entries",lambda h:{mid:SimpleNamespace(fit=[fit],not_for=[],stale=False) for mid,fit in fits.items()})
    assert dispatch.dispatch("Task type: "+task_type,home=home).worker==model_id


def test_explicit_remote_admission_refused_even_for_single_candidate(local, monkeypatch, tmp_path):
    home, models, never = local
    brief = tmp_path / "brief.txt"
    brief.write_text("small task")
    monkeypatch.setattr(dispatch, "_registered_reason", lambda p, h: None)
    decision = dispatch.admit(brief, requested_worker="glm", context={"home": home, "project": tmp_path, "backend": "real"})
    assert not decision.admitted and decision.reason == "external selection disabled"
    never.assert_not_called()


@pytest.mark.parametrize("preferred", [None, "gemini"])
def test_reviewer_remote_request_refused_before_single_or_preferred(local, preferred):
    home, models, never = local
    models[2]["available"] = False
    chosen, excluded, verdict = dispatch.choose_reviewer_verdict(home, "glm", preferred=preferred, backend="real")
    assert chosen is None and verdict.reason == "external selection disabled"
    never.assert_not_called()


def test_reviewer_limit_clock_shared_across_eligibility_filters(local, monkeypatch):
    from datetime import datetime, timezone
    home, _, _ = local
    boundary = datetime(2040, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(dispatch, "_limits", lambda h: {"gemini": {"until": boundary.isoformat()}})
    chosen, excluded, verdict = dispatch.choose_reviewer_verdict(home, "glm", now=boundary)
    assert chosen == "gemini" and "gemini" not in excluded
