"""Gemini через pi (провайдер google-ai-ultra, 16.12.2026): временно до 09.01.2027, малые
квоты, подмога при лимите agy — не основной маршрут (решение владельца). Узкий контракт
ростера и реестра: отдельное ведро квоты (не antigravity-gemini — другой поставщик),
семейство то же, что у той же модели через agy, и hw-run строит план с провайдером,
моделью, уровнями pi и proof по финальному сообщению сессии."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402
import limits  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]
# агент через pi -> та же модель через agy (семейство обязано совпасть)
GEMINI_PI = {"hydrogen-pi": ("hydrogen-agy", "gemini-4-hydrogen"),
             "neon-pi": ("gemini-4-neon", "gemini-4-neon")}


@pytest.fixture
def source(monkeypatch):
    monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(ROOT / "models.yaml"))


def _roster() -> dict:
    return yaml.safe_load((ROOT / "roster.yaml").read_text(encoding="utf-8"))


def test_pi_gemini_route_has_its_own_quota_and_the_agy_family(source):
    by_id = {m["id"]: m for m in _roster()["models"]}
    for agent, (twin, _model) in GEMINI_PI.items():
        block = by_id[agent]["hw_run"]
        assert block["cli"] == "pi" and block["provider"] == "google-ai-ultra"
        assert block["quota"] == "gemini" and block["quota"] != "antigravity-gemini"
        assert block["quota"] in limits.QUOTA_KEYS
        assert block["family"] == by_id[twin]["hw_run"]["family"]
        assert "09.01.2027" in by_id[agent]["note"]


def test_plan_builds_with_the_live_provider_model_and_pi_efforts(source):
    """План записи pi: реестр допускает модель для pi, уровень — токен --thinking
    из каталога pi (совпадает с уровнем), умолчание high."""
    for agent, (_twin, model) in GEMINI_PI.items():
        plan = hw_run.resolve_plan(agent, task_mode="implementation")
        assert plan["cli"] == "pi" and plan["provider"] == "google-ai-ultra"
        assert plan["resolved_model_id"] == model and plan["quota"] == "gemini"
        assert plan["efforts"] == {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh"}
        assert plan["requested_effort"] == "high"
        argv = hw_run.argv_for(plan, "hi")
        assert argv[argv.index("--provider") + 1] == "google-ai-ultra"
        assert argv[argv.index("--model") + 1] == model
        assert argv[argv.index("--thinking") + 1] == "high"


def test_registry_admits_the_models_for_pi_with_the_agy_family(source):
    registry = hw_run.model_registry()
    for _agent, (_twin, model) in GEMINI_PI.items():
        registry.check(model, "pi")  # молчит: модель заявлена и для pi
    assert registry.family_of_model("gemini-4-hydrogen") == frozenset({"hydrogen"})
    assert registry.family_of_model("gemini-4-neon") == frozenset({"gemini-4-neon"})


def test_pi_gemini_route_does_not_widen_the_pi_program_of_legacy_authors(source):
    """route_only_runtimes (16.12): pi-маршруты hydrogen/neon живут в выделенных записях и
    программу pi по умолчанию не расширяют — автор glm-pi (модель glm) без названной модели
    не получает семейства gemini, agy остаётся его независимым ревьюером, а прямой запуск
    Gemini старым именем вне ростера отказывает (только записи-носители)."""
    assert "hydrogen" not in hw_scores.author_families("glm-pi")
    assert "gemini-4-neon" not in hw_scores.author_families("glm-pi")
    assert {"gemini-4-hydrogen", "gemini-4-neon"}.isdisjoint(hw_run.launchable_models("glm-pi"))
    assert hw_scores.reviewer_refusal("agy", "glm-pi") is None  # gemini-flash — не семейство pi-программы
    with pytest.raises(hw_run.HwRunError, match="route-only"):
        hw_run.resolve_plan("glm-pi", "gemini-4-hydrogen", task_mode="review")
    # модели самой pi-программы вне ростера по-прежнему разрешены старому имени
    assert hw_run.resolve_plan("glm-pi", "gpt-6.2-sol", task_mode="review")["resolved_model_id"] == "gpt-6.2-sol"
    # а записи-носители видят то же семейство, что их agy-двойники: план hydrogen-pi строится,
    # agy-ревьюер автору hydrogen-pi отказан с причиной «то же семейство» — семейство нового
    # маршрута определяется по его записям, а не сравнивается с самим собой (ревью Codex)
    hw_run.resolve_plan("hydrogen-pi", task_mode="review")
    reason = hw_scores.reviewer_refusal("agy", "hydrogen-pi")
    assert reason is not None and "то же семейство" in reason


def test_discovered_pi_version_inherits_route_only_runtimes(source, tmp_path, monkeypatch):
    """Обзор поднял новую версию hydrogen через google-ai-ultra (проба успешна): разворачивая
    её, реестр наследует route_only_runtimes базовой записи семейства — программу pi старых
    имён новая версия не расширяет, семейство gemini автору glm-pi не достаётся, прямой
    --model новой версии отказывает (ревью Codex, PR #934 круг 1)."""
    registry = hw_run.model_registry()
    review = tmp_path / "review"
    review.mkdir()
    monkeypatch.setenv("HW_RUN_MODELS_DISCOVERED", str(review / "models_discovered.json"))
    now = datetime.now(timezone.utc)
    iso, epoch = now.isoformat(), now.timestamp()
    lifted = "google-ai-ultra/gemini-4.1-hydrogen"
    payload = {"version": 2, "checked_at": iso, "checked_at_epoch": epoch, "previous_checked_at": None,
               "runtimes": {"pi": {"ids": ["google-ai-ultra/gemini-4-hydrogen", lifted],
                                   "checked_at": iso, "checked_at_epoch": epoch, "error": None,
                                   "added": []}},
               "probes": {"pi": {lifted: {"status": "ok", "at": iso, "at_epoch": epoch,
                                          "reason": None}}}}
    (review / "models_discovered.json").write_text(json.dumps(payload), encoding="utf-8")
    registry.reset_discovered()
    # сама запись версии обзора: runtimes [pi] и унаследованный route-only маршрут pi
    assert registry.find("gemini-4.1-hydrogen") == {"runtimes": ["pi"], "route_only_runtimes": ["pi"]}
    assert "gemini-4.1-hydrogen" not in hw_run.launchable_models("glm-pi")
    assert "hydrogen" not in hw_scores.author_families("glm-pi")
    with pytest.raises(hw_run.HwRunError, match="route-only"):
        hw_run.resolve_plan("glm-pi", "gemini-4.1-hydrogen", task_mode="review")


def test_pi_proof_binds_the_final_message_to_the_planned_model(source):
    """Proof pi — финальное сообщение сессии: модель и провайдер обязаны совпасть с планом
    (verify_runtime: model_mismatch/model_unverified), уровень — с токеном плана."""
    events = [
        {"type": "session", "id": "s1"},
        {"type": "message_end", "message": {"role": "assistant", "model": "gemini-4-hydrogen",
                                            "provider": "google-ai-ultra", "thinkingLevel": "high",
                                            "content": [{"type": "text", "text": "ok"}]}},
        {"type": "agent_end"},
    ]
    plan = hw_run.resolve_plan("hydrogen-pi", task_mode="implementation")
    parsed = hw_run._parse_pi(events, "")
    assert parsed["reported_model"] == plan["resolved_model_id"]
    assert parsed["observed_providers"] == [plan["provider"]]
    assert parsed["reported_thinking"] == plan["native_effort_token"]
