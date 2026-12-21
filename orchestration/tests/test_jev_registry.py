"""Реестр ролей Jev (jev-fit): сторож, jev_fallback, фолбэк через вызывающих."""
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from orchestration.jev import (
    client,
    diff_screen,
    dispatch,
    guard,
    night,
    registry,
    review_plan,
    rules,
    self_check,
    skill_route,
    verdict_screen,
)

REPO = Path(__file__).resolve().parents[2]
JEV_PY = REPO / "orchestration" / "jev"
BRIEF = "маленькая правка: один модуль, тесты зелёные"


def test_roles_yaml_loads_in_repo_roles():
    roles = registry.load_roles()
    assert len(roles) >= len(registry.IN_REPO_HTTP_ROLES)
    assert set(roles) >= registry.IN_REPO_HTTP_ROLES


def test_no_direct_backend_ask_in_jev_modules():
    skip = {"client.py", "registry.py", "fallback.py"}
    offenders = []
    for path in sorted(JEV_PY.glob("*.py")):
        if path.name in skip:
            continue
        text = path.read_text(encoding="utf-8")
        if "client.backend_ask" in text:
            offenders.append(path.name)
    assert offenders == []


def test_missing_role_raises_before_http(monkeypatch):
    roles = dict(registry.load_roles())
    roles.pop("dispatch_worker")
    monkeypatch.setattr(registry, "load_roles", lambda: roles)
    with pytest.raises(registry.RoleNotRegistered):
        registry.ask("dispatch_worker", "s", {"q": {"type": "noul"}})


def test_jev_unavailable_writes_fallback_log(monkeypatch, tmp_path):
    log = tmp_path / "jev_fallback.jsonl"
    monkeypatch.setenv("JEV_FALLBACK_LOG", str(log))

    def boom(*_a, **_k):
        raise client.JevUnavailable("нет ключа")

    monkeypatch.setattr(client, "backend_ask", boom)
    with pytest.raises(registry.JevRoleUnavailable):
        registry.ask("guard", "x", {"guard": {"type": "noul"}})
    row = json.loads(log.read_text(encoding="utf-8").strip())
    assert row["event"] == "jev_fallback" and row["role"] == "guard"
    assert "ключ" in row["reason"]


def _minimal_questions(role_id: str) -> dict:
    from orchestration.jev import dispatch as disp
    from orchestration.jev import rules

    if role_id in ("dispatch_worker", "dispatch_reviewer"):
        role = "worker" if role_id == "dispatch_worker" else "reviewer"
        return disp.dispatch_question({"a": "a"}, role)
    if role_id == "skill_route":
        return rules.skill_route_question({"a": "a"})
    if role_id == "guard":
        return rules.guard_questions()
    if role_id == "night":
        return rules.night_question()
    if role_id == "diff_screen":
        return rules.questions()
    if role_id == "verdict_screen":
        return rules.verdict_evidence_question()
    if role_id == "review_depth":
        return rules.review_depth_question()
    if role_id == "self_check":
        return rules.self_check_question()
    if role_id == "doc_stale":
        return rules.doc_stale_question()
    if role_id == "catalog":
        kind = next(iter(rules.CATALOG_TASK_KINDS))
        return rules.catalog_questions(kind)
    if role_id == "text_standard_eval":
        return {"card": {"type": "noul", "instructions": "x", "true_when": "a", "false_when": "b"}}
    if role_id == "negative_keywords":
        return rules.negative_keyword_questions()
    if role_id == "session_triage":
        return rules.session_triage_questions()
    raise AssertionError(f"неизвестная роль: {role_id}")


@pytest.mark.parametrize("role_id", sorted(registry.IN_REPO_HTTP_ROLES))
def test_each_in_repo_role_fallback_logged(role_id, monkeypatch, tmp_path):
    log = tmp_path / f"fb_{role_id}.jsonl"
    monkeypatch.setenv("JEV_FALLBACK_LOG", str(log))
    monkeypatch.setattr(
        client, "backend_ask",
        lambda *a, **k: (_ for _ in ()).throw(client.JevUnavailable("test")),
    )
    with pytest.raises(registry.JevRoleUnavailable) as exc:
        registry.ask(role_id, "state", _minimal_questions(role_id))
    assert exc.value.role_id == role_id
    assert json.loads(log.read_text(encoding="utf-8").strip())["role"] == role_id


def _fake_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / "install").mkdir(parents=True)
    shutil.copy(REPO / "install" / "roster.py", home / "install" / "roster.py")
    (home / "roster.yaml").write_text(
        (REPO / "roster.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    return home


@pytest.mark.parametrize(
    "role_id, invoke",
    [
        ("guard", lambda m, h: guard.guard("rm -rf /var", backend="real")),
        ("skill_route", lambda m, h: skill_route.route(
            "x" * 80 + " orchestration pytest lane relay refactor",
            {"a": "a", "b": "b"}, backend="real")),
        ("night", lambda m, h: night.night_safe(["line | task"], backend="real")),
        ("dispatch_worker", lambda m, h: dispatch.dispatch(BRIEF, home=h, backend="real")),
        ("diff_screen", lambda m, h: diff_screen.screen(
            "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n",
            backend="real")),
        ("verdict_screen", lambda m, h: verdict_screen.screen_verdict(
            "свой замер: pytest -q", backend="real")),
        ("self_check", lambda m, h: self_check.self_check(
            "## Objective\n1. критерий один\n", "diff --git a/x b/x\n", backend="real")),
        ("review_depth", lambda m, h: review_plan.real_depth_ask("state", backend="real")),
    ],
)
def test_each_in_repo_role_caller_fallback(role_id, invoke, monkeypatch, tmp_path, capsys):
    log = tmp_path / "fb.jsonl"
    monkeypatch.setenv("JEV_FALLBACK_LOG", str(log))
    home = _fake_home(tmp_path)

    def boom(*_a, **_k):
        raise client.JevUnavailable("caller-test")

    monkeypatch.setattr(client, "backend_ask", boom)
    if role_id == "dispatch_worker":
        result = invoke(monkeypatch, home)
        assert result.worker is None and result.reason == "external selection disabled"
        assert result.model_call is False and result.cost_usd == 0
        assert not log.exists() and capsys.readouterr().err == ""
        return
    if role_id == "review_depth":
        with pytest.raises(client.JevUnavailable):
            invoke(monkeypatch, home)
    else:
        invoke(monkeypatch, home)
    assert "jev_fallback:" in capsys.readouterr().err
    row = json.loads(log.read_text(encoding="utf-8").strip())
    assert row["role"] == role_id


def test_log_fallback_prints_stderr_without_path(capsys):
    registry.log_fallback("guard", "тест")
    err = capsys.readouterr().err
    assert "jev_fallback:" in err and "guard" in err


def test_summarize_costs_p50_and_fallback_share(tmp_path):
    cost = tmp_path / "jev_cost.jsonl"
    fb = tmp_path / "jev_fallback.jsonl"
    cost.write_text(
        "\n".join([
            json.dumps({"kind": "guard", "cost": 0.001}),
            json.dumps({"kind": "guard", "cost": 0.003}),
            json.dumps({"kind": "diff_screen", "cost": 0.002}),
        ]) + "\n",
        encoding="utf-8",
    )
    fb.write_text(json.dumps({"event": "jev_fallback", "role": "guard"}) + "\n", encoding="utf-8")
    summary = registry.summarize_costs(cost, fb)
    assert summary["guard"]["requests"] == 2
    assert summary["diff_screen"]["requests"] == 1


def test_summarize_latency_p50_ms(tmp_path):
    cost = tmp_path / "jev_cost.jsonl"
    fb = tmp_path / "jev_fallback.jsonl"
    cost.write_text(
        "\n".join([
            json.dumps({"kind": "guard", "latency_ms": 100.0, "cost": 0.001}),
            json.dumps({"kind": "guard", "latency_ms": 300.0, "cost": 0.002}),
        ]) + "\n",
        encoding="utf-8",
    )
    fb.write_text(json.dumps({"event": "jev_fallback", "role": "guard"}) + "\n", encoding="utf-8")
    summary = registry.summarize_latency(cost, fb)
    assert summary["guard"]["p50_ms"] == 200.0
    assert summary["guard"]["p95_ms"] == 300.0
    assert summary["guard"]["fallbacks"] == 1


def test_empty_latency_log_not_pass_summary(tmp_path):
    assert registry.summarize_latency(tmp_path / "missing.jsonl") == {}


def test_disabled_fallback_logging_is_red(monkeypatch, tmp_path):
    log = tmp_path / "jev_fallback.jsonl"
    monkeypatch.setenv("JEV_FALLBACK_LOG", str(log))
    monkeypatch.setattr(registry, "log_fallback", lambda *a, **k: None)

    def boom(*_a, **_k):
        raise client.JevUnavailable("x")

    monkeypatch.setattr(client, "backend_ask", boom)
    with pytest.raises(registry.JevRoleUnavailable):
        registry.ask("night", "line", {"night": {"type": "noul"}})
    assert not log.exists(), "отключённый jev_fallback должен ломать контракт п.4"


def test_registry_ask_parallel_typesafe_never_hits_openrouter(monkeypatch):
    """Гонка os.environ в registry.ask не должна слать TypeSafe-роли на OpenRouter."""
    monkeypatch.delenv("PI_TYPESAFE_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-openrouter-test")
    urls: list[str] = []
    lock = threading.Lock()

    def post(url, **_kwargs):
        with lock:
            urls.append(url)
        raise client.JevUnavailable("stop")

    monkeypatch.setattr(client.requests, "post", post)
    roles = ("guard", "diff_screen", "night", "skill_route", "verdict_screen")

    def one(role_id: str) -> None:
        try:
            registry.ask(role_id, "s", _minimal_questions(role_id), backend="real")
        except registry.JevRoleUnavailable:
            pass

    with ThreadPoolExecutor(max_workers=len(roles)) as pool:
        list(pool.map(one, roles))

    assert client.URL not in urls
    assert urls == []


def test_typesafe_role_rejects_openrouter_only_before_http(monkeypatch):
    sent = []

    def intercepted(*_a, **_k):
        sent.append(1)
        raise client.JevUnavailable("не должно быть HTTP")

    monkeypatch.delenv("PI_TYPESAFE_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-openrouter-test")
    monkeypatch.setattr(client.requests, "post", intercepted)
    with pytest.raises(registry.JevRoleUnavailable) as exc:
        registry.ask("guard", "synthetic", rules.guard_questions(), backend="real")
    assert sent == []
    assert "OpenRouter" in str(exc.value)


def test_hold_task_fallback_redacts_secret_names():
    from orchestration.jev.fallback import apply

    out = apply(
        "catalog",
        client.JevUnavailable("OPENROUTER_API_KEY bad"),
        task={"kind": "catalog_photo"},
        backend="mock",
    )
    blob = json.dumps(out, ensure_ascii=False)
    assert "OPENROUTER_API_KEY" not in blob
    assert "credential configuration" in blob


def test_guard_registry_removal_red(monkeypatch):
    roles = dict(registry.load_roles())
    roles.pop("dispatch_worker")
    monkeypatch.setattr(registry, "load_roles", lambda: roles)
    called = []
    monkeypatch.setattr(client, "backend_ask", lambda *a, **k: called.append(1))
    with pytest.raises(registry.RoleNotRegistered):
        registry.ask("dispatch_worker", "s", {})
    assert called == []
