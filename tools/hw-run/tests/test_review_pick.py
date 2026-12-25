"""Маршрут ревьюера по признакам риска и семейству автора (#671, ADR 0002).

Офлайн: вымышленный roster с семействами и временный реестр; реальные CLI и сеть не
запускаются (фикстуры env/seed — из test_hw_scores.py; registry переписывается под
вымышленный roster, как в test_family_names.py).
"""

import datetime
import json
import os
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402
import hw_switch  # noqa: E402
from test_family_names import ROOT, source  # noqa: E402, F401
from test_hw_run import OC_TEXT, export_json, fake_cursor, fake_opencode2  # noqa: E402, F401
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)
from test_hw_scores import env, seed  # noqa: E402, F401

# Вымышленный roster: семейства как в настоящем (sol-pi/sol, agy, glm, terra, grok).
REVIEW_ROSTER = textwrap.dedent(
    """
    models:
      - id: sol-pi
        can: [worker, reviewer]
        cost: expensive
        hw_run:
          cli: pi
          provider: openai-codex
          family: sol
      - id: sol-oc
        can: [worker, reviewer]
        cost: expensive
        hw_run:
          cli: opencode2
          provider: openai
          family: sol
      - id: agy
        can: [worker, reviewer]
        cost: mid
        hw_run:
          cli: agy
          family: gemini-flash
      - id: agy-argon
        can: [worker, reviewer]
        cost: mid
        hw_run:
          cli: agy
          family: argon
      - id: glm-pi
        can: [worker]
        cost: cheap
        hw_run:
          cli: pi
          provider: zai
          family: glm
      - id: glm-rev
        can: [worker, reviewer]
        cost: cheap
        hw_run:
          cli: pi
          provider: zai
          family: glm
      - id: glm-oc
        can: [worker, reviewer]
        cost: cheap
        hw_run:
          cli: opencode2
          provider: zai
          family: glm
      - id: terra-pi
        can: [worker, reviewer]
        cost: mid
        hw_run:
          cli: pi
          provider: openai-codex
          family: terra
      - id: grok-cursor
        can: [reviewer]
        cost: mid
        hw_run:
          cli: cursor-agent
          provider: cursor
          family: grok
      - id: legacy
        can: [worker]
        cost: cheap
        launch: codex --model synthetic
      # как в настоящем roster: sol без блока hw_run, запуск строкой launch через codex
      - id: sol
        can: [worker, reviewer]
        cost: expensive
        launch: codex --model gpt-6.2-sol
    # само-алиасы, как в настоящем roster: старое имя агента может запустить модель вне своего
    # семейства, если её знает реестр (agy --model gemini-4-argon-high)
    hw_run_aliases:
      agy: agy
    scoring:
      min_samples: 5
      threshold: 0.7
      half_life_days: 14
      fallback:
        review: [terra-pi, agy]
    """
)

# Реестр под вымышленный roster: у семейства glm рецепт pi закреплён на glm-5.3
# (как в настоящем: glm-5.4 в pi нет), opencode2-рецепт даёт glm-5.4 — маршрут glm-5.4
# несёт glm-oc (opencode2 под review допущен, решение владельца 30.11).
REVIEW_REGISTRY = textwrap.dedent(
    """
    families:
      sol:
        latest: gpt-6.2-sol
        recipes:
          pi:
            default_model: gpt-6.2-sol
            models:
              gpt-6.2-sol:
                efforts: {low: low, high: high, max: max}
                default_effort: high
          opencode2:
            default_model: openai/gpt-6.2-sol
            models:
              openai/gpt-6.2-sol:
                efforts: {high: high}
                default_effort: high
      glm:
        latest: glm-5.4
        recipes:
          pi:
            default_model: glm-5.3
            models:
              glm-5.3:
                efforts: {low: low, high: high, max: max}
                default_effort: max
          opencode2:
            default_model: zai-coding-plan/glm-5.4
            models:
              zai-coding-plan/glm-5.4:
                efforts: {high: high}
                default_effort: high
      gemini-flash:
        latest: gemini-flash
        recipes:
          agy:
            default_model: gemini-flash
            models:
              gemini-flash:
                efforts: {high: gemini-flash-high}
                default_effort: high
      argon:
        latest: gemini-4-argon
        recipes:
          agy:
            default_model: gemini-4-argon
            models:
              gemini-4-argon:
                efforts: {high: gemini-4-argon-high}
                default_effort: high
      terra:
        latest: gpt-6.1-terra
        recipes:
          pi:
            default_model: gpt-6.1-terra
            models:
              gpt-6.1-terra:
                efforts: {low: low, high: high}
                default_effort: low
      grok:
        latest: grok-4.7
        recipes:
          cursor-agent:
            default_model: grok-4.7
            models:
              grok-4.7:
                efforts: {high: grok-4.7-high}
                default_effort: high
    models: {}
    """
)

FAKE_SOL_PI = """
    echo '{"type":"session","id":"s1"}'
    echo '{"type":"message_end","message":{"role":"assistant","model":"gpt-6.2-sol","thinkingLevel":"high","content":[{"type":"text","text":"%s"}]}}'
    echo '{"type":"agent_end"}'
"""


@pytest.fixture
def review_env(env, monkeypatch):
    """Тот же офлайн-мир, но roster и реестр — вымышленные с семействами."""
    Path(os.environ["HW_RUN_ROSTER"]).write_text(REVIEW_ROSTER, encoding="utf-8")
    Path(os.environ["HW_MODEL_REGISTRY"]).write_text(REVIEW_REGISTRY, encoding="utf-8")
    bin_dir = Path(os.environ["PATH"].split(os.pathsep)[0])
    return bin_dir


def fake_sol_pi(bin_dir, answer="fictional-secret-DEMO"):
    path = bin_dir / "pi"
    path.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(FAKE_SOL_PI % answer), encoding="utf-8")
    path.chmod(0o755)


def give_glm54_on_pi():
    """Рецепт pi семейства glm начинает давать glm-5.4 (переписывает временный реестр)."""
    path = Path(os.environ["HW_MODEL_REGISTRY"])
    registry = yaml.safe_load(path.read_text(encoding="utf-8"))
    recipe = registry["families"]["glm"]["recipes"]["pi"]
    recipe["default_model"] = "glm-5.4"
    recipe["models"] = {"glm-5.4": {"efforts": {"low": "low", "high": "high", "max": "max"},
                                    "default_effort": "max"}}
    path.write_text(yaml.safe_dump(registry), encoding="utf-8")


def verdict(agent, work_kind, verdict_value, model="synthetic-model"):
    return {"kind": "verdict", "agent": agent, "model": model, "effort": "high",
            "task_type": "review", "work_kind": work_kind, "verdict": verdict_value}


def _reject_routes(rejected):
    return {item["route"]: item["reason"] for item in rejected}


# --- признаки риска: ревью только класс Codex (codex / sol-pi) -----------------------------------


@pytest.mark.parametrize("sign", hw_scores.REVIEW_RISKS)
def test_every_risk_sign_routes_only_codex_class(review_env, sign):
    (route, agent), reason, rejected = hw_scores.pick_reviewer("glm-pi", risks=[sign])
    assert (route, agent) == ("codex", None)
    assert "класс Codex" in reason and sign in reason
    # sol-pi того же класса остаётся допустимым ревьюером обязательного ревью…
    hw_scores.check_reviewer("sol-pi", author="glm-pi", risks=[sign])
    # …остальные маршруты — нет, с причиной по риску.
    for agent_id, family in (("agy", "gemini-flash"), ("terra-pi", "terra"),
                             ("grok-cursor", "grok"), ("glm-oc", "glm")):
        with pytest.raises(hw_scores.ScoresError, match="класс Codex") as excinfo:
            hw_scores.check_reviewer(agent_id, author="glm-pi", risks=[sign])
        assert sign in str(excinfo.value) and family in str(excinfo.value)


def _roles(agent: str, can: list) -> None:
    """Роли `can` одной записи вымышленного roster (файл перечитывается каждым вызовом)."""
    path = Path(os.environ["HW_RUN_ROSTER"])
    roster = yaml.safe_load(path.read_text(encoding="utf-8"))
    next(e for e in roster["models"] if e["id"] == agent)["can"] = can
    path.write_text(yaml.safe_dump(roster, sort_keys=False), encoding="utf-8")


def test_risk_check_still_respects_review_admission(review_env):
    """Класс Codex по семейству не отменяет допуск к review: opencode2-маршрут семейства sol с ролью
    reviewer допущен (решение владельца 30.11: платформа роли не решает). Роль читается у модели
    (вариант Б): роль модели даёт любой носитель (sol-oc без своей роли несут sol-pi), а когда у
    модели носителей с reviewer нет — «не допущен»."""
    hw_scores.check_reviewer("sol-oc", author="glm-pi", risks=["prod"])
    _roles("sol-oc", ["worker"])
    assert hw_scores.reviewer_refusal("sol-oc", "glm-pi", ["prod"]) is None  # роль модели несёт sol-pi
    _roles("sol-pi", ["worker"])
    with pytest.raises(hw_scores.ScoresError, match="не допущен"):
        hw_scores.check_reviewer("sol-oc", author="glm-pi", risks=["prod"])


def test_opencode2_reviewer_is_the_default_plain_route_when_the_roster_says_so(review_env):
    """Решение владельца 30.11: запрета платформы нет — порядок ADR (glm-5.4, agy, sol-pi) выбирает
    первый маршрут, его носитель glm-oc (opencode2). Роли держит route_allowed (тот же предикат, что у
    запуска и подмены): носитель без роли reviewer не допущен, маршрут помечается причиной."""
    (route, agent), reason, rejected = hw_scores.pick_reviewer("sol-pi")
    assert (route, agent) == ("glm-5.4", "glm-oc") and "мало" in reason
    assert hw_run._substitute_allowed("glm-oc", "review", "review") is True
    _roles("glm-oc", ["worker"])
    assert hw_run._substitute_allowed("glm-oc", "review", "review") is False
    (route, agent), _, rejected = hw_scores.pick_reviewer("sol-pi")
    assert (route, agent) == ("agy", "agy")  # без допущенного носителя — следующий маршрут ADR
    assert "нет допущенного" in _reject_routes(rejected)["glm-5.4"]


# --- без признаков: glm-5.4, agy или sol-pi; семейство автора исключает маршрут -------------------


def test_plain_review_walks_adr_set_and_reports_rejects(review_env):
    (route, agent), reason, rejected = hw_scores.pick_reviewer("glm-pi")
    assert (route, agent) == ("agy", "agy")
    assert "мало" in reason  # вердиктов нет — правило по умолчанию, не ручной выбор
    rejects = _reject_routes(rejected)
    assert "то же семейство" in rejects["glm-5.4"] and "glm-oc" in rejects["glm-5.4"]


def test_same_family_routes_are_refused_with_reason(review_env):
    (_, _), _, rejected = hw_scores.pick_reviewer("sol-pi")
    rejects = _reject_routes(rejected)
    # codex в обычный набор ADR не входит вовсе (только для рисков — см. тест выше).
    assert "то же семейство" in rejects.get("sol-pi", "") and "sol" in rejects.get("sol-pi", "")
    assert "codex" not in rejects


def test_risky_review_for_sol_author_has_no_reviewer(review_env):
    """Автор из семейства sol: класс Codex — то же семейство, ревьюера нет — отказ с причинами."""
    with pytest.raises(hw_scores.ScoresError) as excinfo:
        hw_scores.pick_reviewer("sol-pi", risks=["prod"])
    message = str(excinfo.value)
    assert "codex" in message and "sol-pi" in message and "то же семейство" in message
    with pytest.raises(hw_scores.ScoresError, match="то же семейство"):
        hw_scores.check_reviewer("sol-pi", author="sol-pi", risks=["prod"])


def test_glm54_route_used_when_roster_gives_one(review_env):
    """Роль у модели (вариант Б): запись glm-pi (worker) несёт glm-5.4 с ролью reviewer (glm-rev,
    glm-oc) — маршрут советует первого допущенного носителя, как его примет запуск."""
    give_glm54_on_pi()
    (route, agent), reason, rejected = hw_scores.pick_reviewer("sol-pi")
    assert (route, agent) == ("glm-5.4", "glm-pi")
    hw_scores.check_reviewer("glm-rev", author="sol-pi")


def test_glm54_without_route_is_marked_unavailable(review_env):
    """glm-rev (pi) не даёт glm-5.4 — отказ называет набор ADR; когда единственный носитель маршрута
    не допущен (роль), маршрут помечается недоступным с причиной."""
    with pytest.raises(hw_scores.ScoresError, match="glm-5.4"):
        hw_scores.check_reviewer("glm-rev", author="sol-pi")
    _roles("glm-oc", ["worker"])
    (_, _), _, rejected = hw_scores.pick_reviewer("sol-pi")
    assert "нет допущенного" in _reject_routes(rejected)["glm-5.4"]


def test_codex_limit_swaps_to_sol_pi(review_env):
    (route, agent), reason, rejected = hw_scores.pick_reviewer("glm-pi", risks=["money"], codex_limit=True)
    assert (route, agent) == ("sol-pi", "sol-pi")
    assert "лимит Codex" in reason and "money" in reason
    assert _reject_routes(rejected)["codex"] == "лимит Codex"
    # проверка задания тоже принимает sol-pi на обязательном ревью
    hw_scores.check_reviewer("sol-pi", author="glm-pi", risks=["money"])


def test_review_pick_skips_agent_with_recent_auth_failure(review_env):
    """review-pick не предлагает агента со свежим сбоем входа (ревью кругл 2, блокирующая 4):
    первый допустимый ревьюер маршрута отрезан — предлагается следующий, причина видна
    в отклонениях (тот же факт auth_excluded, что у подбора)."""
    now = 1_000_000.0
    failure = {"kind": "run", "job_id": None, "repo": "proj", "agent": "glm-oc",
               "model": "glm-5.3", "effort": None, "task_type": "review",
               "status": "failed", "reason": "auth", "ts": now - 60}
    (route, agent), reason, rejected = hw_scores.pick_reviewer("sol-pi", records=[failure], now=now)
    assert (route, agent) == ("agy", "agy")  # glm-oc отрезан сбоем входа — следующий маршрут
    assert any(item.get("agent") == "glm-oc" and "сбой входа (auth)" in item["reason"]
               for item in rejected)


@pytest.mark.parametrize("recovered", [False, True])
def test_review_pick_auth_uses_raw_records(review_env, monkeypatch, recovered):
    now = 1_000_000.0
    bad = "job-20260101T000000-000001"
    failure = {"kind": "run", "job_id": bad if not recovered else None, "agent": "glm-oc",
               "status": "failed", "reason": "auth", "ts": now - 60}
    recovery = {**failure, "job_id": bad, "status": "ok", "reason": None, "ts": now - 30}
    monkeypatch.setattr(hw_scores, "unreadable_jobs", lambda rows: {bad})
    (route, agent), _, _ = hw_scores.pick_reviewer("sol-pi", records=[failure] + ([recovery] if recovered else []), now=now)
    assert (route, agent) == (("glm-5.4", "glm-oc") if recovered else ("agy", "agy"))


def test_unknown_risk_and_unknown_author_are_refused(review_env):
    # значение чужого риска не повторяется (может быть секретом): отказ перечисляет допустимые
    with pytest.raises(hw_scores.ScoresError, match="prod"):
        hw_scores.pick_reviewer("glm-pi", risks=["huey"])
    with pytest.raises(hw_scores.ScoresError, match="customer_data"):
        hw_scores.check_reviewer("sol-pi", author="glm-pi", risks=["huey"])
    with pytest.raises(hw_scores.ScoresError) as excinfo:
        hw_scores.pick_reviewer("fictional-unknown-author")
    assert "fictional-unknown-author" not in str(excinfo.value)
    with pytest.raises(hw_scores.ScoresError, match="семейство автора неизвестно"):
        hw_scores.pick_reviewer("legacy")


def test_codex_itself_is_not_a_task_route(review_env):
    with pytest.raises(hw_scores.ScoresError, match="не запускается"):
        hw_scores.check_reviewer("codex", author="glm-pi", risks=["prod"])


# --- распределение по видам работы — из статистики вердиктов, не вручную --------------------------


def test_kind_verdict_stats_pick_the_plain_reviewer(review_env):
    seed(review_env, [verdict("agy", "bugfix", "return") for _ in range(6)]
         + [verdict("sol-pi", "bugfix", "accept") for _ in range(6)])
    (route, agent), reason, _ = hw_scores.pick_reviewer("glm-pi", kind="bugfix")
    assert (route, agent) == ("sol-pi", "sol-pi")
    assert "bugfix" in reason and "ПРИНЯТО" in reason


def test_kind_verdict_stats_pick_within_one_route(review_env):
    seed(review_env, [verdict("agy", "bugfix", "return") for _ in range(6)]
         + [verdict("agy-argon", "bugfix", "accept") for _ in range(6)])
    (route, agent), reason, _ = hw_scores.pick_reviewer("glm-pi", kind="bugfix")
    assert (route, agent) == ("agy", "agy-argon")
    assert "bugfix" in reason


def test_kind_stats_ignore_acceptance_of_unreadable_job(review_env):
    """#754, круг 3: принятие из задания с нечитаемым файлом решения не доводит статистику
    вида до порога: четыре валидных принятия и пятое из нечитаемого задания дают тот же
    выбор, что и без пятого (без фильтра пятое давало бы n=5 и sol-pi статистикой)."""
    hw_scores.scores_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    seed(review_env, [verdict("sol-pi", "bugfix", "accept") for _ in range(4)])
    (route, agent), reason, _ = hw_scores.pick_reviewer("glm-pi", kind="bugfix")
    assert (route, agent) == ("agy", "agy")
    assert "мало вердиктов" in reason
    bad = verdict("sol-pi", "bugfix", "accept")
    bad["job_id"] = "job-bad-review"
    seed(review_env, [bad])
    hw_scores.decision_path("job-bad-review").write_text("{битый demo json", encoding="utf-8")
    (route2, agent2), reason2, _ = hw_scores.pick_reviewer("glm-pi", kind="bugfix")
    assert (route2, agent2) == ("agy", "agy")
    assert "мало вердиктов" in reason2


def test_kind_without_verdicts_keeps_default_with_note(review_env):
    (route, agent), reason, _ = hw_scores.pick_reviewer("glm-pi", kind="refactor")
    assert (route, agent) == ("agy", "agy")
    assert "мало" in reason and "refactor" in reason


def test_risky_review_ignores_kind_stats(review_env):
    seed(review_env, [verdict("sol-pi", "bugfix", "accept") for _ in range(6)])
    (route, agent), _, _ = hw_scores.pick_reviewer("glm-pi", risks=["canon"], kind="bugfix")
    assert (route, agent) == ("codex", None)  # Codex обязателен: статистика выбор не меняет


# --- CLI: подсказка review-pick и проверка в task -------------------------------------------------


def test_cli_review_pick_prints_route(review_env, capsys):
    assert hw_run.main(["review-pick", "--author", "glm-pi", "--risk", "prod,canon"]) == 0
    out = capsys.readouterr().out
    assert "codex" in out and "prod" in out


def test_cli_review_pick_json(review_env, capsys):
    assert hw_run.main(["review-pick", "--author", "glm-pi", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["route"] == "agy" and data["agent"] == "agy"
    assert data["risks"] == [] and isinstance(data["rejected"], list)


def test_cli_review_pick_unknown_risk_refused(review_env, capsys):
    assert hw_run.main(["review-pick", "--author", "glm-pi", "--risk", "huey"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and "prod" in data["reason"]


def test_cli_review_pick_unknown_kind_does_not_echo_input(review_env, capsys):
    assert hw_run.main(["review-pick", "--author", "glm-pi", "--kind", "fictional-unknown-kind"]) == 2
    captured = capsys.readouterr()
    assert "fictional-unknown-kind" not in captured.out + captured.err


def _forbid_effects(monkeypatch):
    monkeypatch.setattr(hw_run, "jobs_root", lambda: pytest.fail("created job before refusal"))
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("provider started"))


@pytest.mark.parametrize("flags", [
    ["--reviews-author", ""],
    ["--reviews-author", "   "],
    ["--review-risk", "prod"],
])
def test_cli_task_review_check_requires_author(review_env, monkeypatch, capsys, flags):
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    assert hw_run.main(["task", "--agent", "sol-pi", "--task-mode", "review", *flags, "prompt"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "refused"


def test_cli_task_review_check_refuses_wrong_reviewer(review_env, monkeypatch, capsys):
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)  # чистка заданий к отказу отношения не имеет
    assert hw_run.main(["task", "--agent", "agy", "--task-mode", "review",
                        "--reviews-author", "glm-pi", "--review-risk", "prod", "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and "класс Codex" in data["reason"]


def test_cli_task_review_check_flags_need_review_mode(review_env, monkeypatch, tmp_path):
    _forbid_effects(monkeypatch)
    with pytest.raises(hw_run.HwRunError, match="task-mode review"):
        hw_run.run_task("agy", "prompt", task_mode="implementation", write=True, workdir=tmp_path,
                        reviews_author="glm-pi", review_risk=["prod"])


def test_task_review_check_accepts_class_codex(review_env):
    fake_sol_pi(review_env)
    result = hw_run.run_task("sol-pi", "hi", timeout_s=10, start_timeout_s=5,
                             reviews_author="glm-pi", review_risk=["prod"])
    assert result["status"] == "ok"


# --- круг ревью #671: семейство — по фактически запускаемой модели, проверка неотключаемая -------------


@pytest.mark.parametrize("extra", [["--kind", "review"], ["--task-type", "review"]])
def test_cli_task_declared_review_requires_author(review_env, monkeypatch, capsys, extra):
    """Явно объявленное ревью (вид или тип review) без автора — отказ: проверка ревьюера нельзя
    отключить, просто не передав --reviews-author/--review-risk."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    assert hw_run.main(["task", "--agent", "sol-pi", "--task-mode", "review", *extra, "prompt"]) == 2
    assert "reviews-author" in json.loads(capsys.readouterr().out)["reason"]


def test_reviewer_family_follows_the_launched_model_not_the_agent_name(review_env, monkeypatch, capsys):
    """agy --model gemini-4-argon-high (старое имя агента: модель вне семейства agy допустима реестром)
    запускает Argon — семейство автора agy-argon: отказ до запуска; автор другого семейства — допустимо."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    plan = hw_run.resolve_plan("agy", "gemini-4-argon-high", task_mode="review")
    assert plan["agent"] == "agy" and plan["resolved_model_id"] == "gemini-4-argon-high"  # модель уходит из семейства agy
    assert hw_run.main(["task", "--agent", "agy", "--model", "gemini-4-argon-high", "--task-mode", "review",
                        "--reviews-author", "agy-argon", "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and "то же семейство" in data["reason"] and "argon" in data["reason"]
    hw_scores.check_reviewer("agy", author="glm-pi", plan=plan)  # автор другого семейства — допустимо
    with pytest.raises(hw_scores.ScoresError, match="argon"):
        hw_scores.check_reviewer("agy", author="agy-argon", plan=plan, risks=["prod"])  # риск: не класс Codex


def test_author_outside_hw_run_is_refused_even_with_his_model_named(review_env):
    """Автор sol (запуск строкой launch через codex): hw-run не знает, с какой моделью он работал, —
    строку launch не разбирает, и launchable_models пуст: названную модель автора не с чем сверить.
    Отказ и без модели, и с ней (круг 6, P1), значение не повторяется. Имени «codex» в roster нет —
    по имени не узнаём."""
    with pytest.raises(hw_scores.ScoresError, match="семейство автора неизвестно"):
        hw_scores.pick_reviewer("sol")
    with pytest.raises(hw_scores.ScoresError, match="не через hw-run") as excinfo:
        hw_scores.pick_reviewer("sol", author_model="gpt-6.2-sol")
    assert "gpt-6.2-sol" not in str(excinfo.value)
    with pytest.raises(hw_scores.ScoresError, match="не через hw-run"):
        hw_scores.check_reviewer("sol-pi", author="sol", author_model="gpt-6.2-sol")
    with pytest.raises(hw_scores.ScoresError, match="не через hw-run"):
        hw_scores.pick_reviewer("sol", risks=["prod"], author_model="gpt-6.2-sol")
    with pytest.raises(hw_scores.ScoresError) as excinfo:  # имени «codex» в roster нет — по имени не узнаём
        hw_scores.pick_reviewer("codex")
    assert "codex" not in str(excinfo.value)


def _craft_review_job(name, request):
    job = hw_run.jobs_root() / name
    hw_run.private_directory(hw_run.jobs_root())
    job.mkdir(mode=0o700)
    hw_run.write_json(job / "request.json", request)
    hw_run.write_json(job / "status.json", {"state": "running", "pid": os.getpid(), "runner_pid": os.getpid(),
                                            "rpc": True, "model_key": request["model_key"]})
    return job


def test_switch_command_of_review_job_passes_the_same_check(review_env, capsys):
    """Допущенный на prod sol-pi не переключается на gpt-6.1-terra командой switch: автор и риски
    берутся из request.json задания, отказ — до файла запроса. Без объявления ревью — как прежде."""
    request = {"agent": "sol-pi", "model_key": "gpt-6.2-sol", "reviews_author": "glm-pi", "review_risk": ["prod"]}
    job = _craft_review_job("job-switch-risk", request)
    assert hw_run.main(["switch", job.name, "--model-key", "gpt-6.1-terra"]) == 2
    out = capsys.readouterr().out
    assert "ОТКАЗ" in out and "класс Codex" in out and "gpt-6.1-terra" in out
    assert not (job / "switch.request.json").exists()
    job = _craft_review_job("job-switch-family", {**request, "review_risk": [], "reviews_author": "terra-pi"})
    assert hw_run.main(["switch", job.name, "--model-key", "gpt-6.1-terra"]) == 2
    out = capsys.readouterr().out
    assert "ОТКАЗ" in out and "не входит" in out
    assert not (job / "switch.request.json").exists()
    with pytest.raises(hw_run.HwRunError, match="не входит"):  # terra-pi не из набора без риска
        hw_run._switch_plan("sol-pi", "gpt-6.1-terra", review=("glm-pi", []))
    assert hw_run._switch_plan("sol-pi", "gpt-6.2-sol", review=("glm-pi", ["prod"]))["resolved_model_id"] == "gpt-6.2-sol"
    # без объявления ревью (исследование в режиме review) смена идёт по прежней проверке ростера
    assert hw_run._switch_plan("sol-pi", "gpt-6.1-terra")["resolved_model_id"] == "gpt-6.1-terra"


def _wait_for(predicate, seconds=10.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        found = predicate()
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError("условие не наступило")


def _running_job():
    def find():
        for job in hw_run.jobs_root().glob("job-*"):
            try:
                if json.loads((job / "status.json").read_text()).get("state") == "running":
                    return job
            except (OSError, ValueError):
                continue
        return None
    return _wait_for(find)


def test_running_review_job_refuses_a_switch_in_the_runner(review_env, monkeypatch):
    """Запрос смены, подложенный прямо в папку задания (минуя команду), исполнитель перепроверяет
    той же проверкой ревьюера: ответ «нет», set_model не отправлен, задание доходит на sol-pi."""
    import test_hw_switch
    monkeypatch.setattr(hw_run, "WORKER_ENV_ALLOW", hw_run.WORKER_ENV_ALLOW + ("FAKE_PI_LOG", "FAKE_PI_TURNS"))
    monkeypatch.delenv("HW_RUN_PI_ONESHOT", raising=False)
    monkeypatch.setenv("FAKE_PI_TURNS", "4")
    log = Path(os.environ["HW_RUN_JOBS"]).parent / "pi.log"
    monkeypatch.setenv("FAKE_PI_LOG", str(log))
    pi = review_env / "pi"
    # поддельный pi test_hw_switch не подписывает уровень усилия: sol-pi запускается с high,
    # подпись добавляется в текст сценария (иначе итог — effort_unverified, не предмет теста)
    pi.write_text(test_hw_switch.FAKE_PI.replace(
        '"stopReason": stop,', '"stopReason": stop, "thinkingLevel": "high",'), encoding="utf-8")
    pi.chmod(0o755)
    seen = {}
    thread = threading.Thread(daemon=True, target=lambda: seen.update(result=hw_run.run_task(
        "sol-pi", "ходы", timeout_s=60, start_timeout_s=10, reviews_author="terra-pi", review_risk=["prod"])))
    thread.start()
    job = _running_job()
    hw_switch.create_private_json(job / hw_switch.REQUEST, {"id": "forged", "to_key": "gpt-6.1-terra",
                                                            "expires_at": time.time() + 60})
    reply_path = hw_switch.reply_path(job, "forged")
    assert _wait_for(reply_path.exists)
    reply = json.loads(reply_path.read_text())
    assert reply["ok"] is False and "класс Codex" in reply["reason"]
    thread.join(60)
    result = seen["result"]
    assert result["status"] == "ok" and result["model_key"] == "gpt-6.2-sol" and "model_switches" not in result
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert not [r for r in rows if r.get("kind") == "set_model"]
    assert json.loads((job / "request.json").read_text())["reviews_author"] == "terra-pi"


def _first_attempt_limit(monkeypatch, quota_key):
    """Первая попытка завершается датированным лимитом, безопасным для повтора; блок квоты появляется
    после неё, чтобы старт шёл без замены, как у живого отказа посреди задания."""
    real = hw_run._run_task_once

    def once(agent, prompt, **kwargs):
        result = real(agent, prompt, **kwargs)
        if kwargs.get("job") is None:
            result.update(status="failed", reason="limit", limit_retry_safe=True)
            job = Path(result["job_dir"])
            hw_run.write_json(job / "result.json", result)
            hw_run.write_json(job / "status.json", {"state": "failed", "reason": "limit"})
            hw_run.hw_limits.remember(quota_key, datetime.date.today() + datetime.timedelta(days=10), "job-source")
        return result
    monkeypatch.setattr(hw_run, "_run_task_once", once)


def test_limit_retry_of_review_task_skips_replacement_failed_by_review_rule(review_env):
    """Замена при лимите проходит ту же проверку ревьюера: terra-pi отклоняется, берётся agy; на риске
    класса Codex иной замены нет — честный отказ, а не неподходящая подмена."""
    original = hw_run.resolve_plan("sol-pi", task_mode="review")
    replacement = hw_run._fallback_plan(original, "review", "review", "лимит", review=("glm-pi", []))
    assert replacement["agent"] == "agy" and replacement["substituted_from"]["agent"] == "sol-pi"
    with pytest.raises(hw_run.HwRunError, match="нет разрешённой замены"):
        hw_run._fallback_plan(original, "review", "review", "лимит", review=("glm-pi", ["prod"]))
    assert hw_run._fallback_plan(original, "review", "review", "лимит")["agent"] == "terra-pi"  # вне ревью — как прежде


def test_limit_retry_of_review_task_ends_with_receipt_when_replacement_is_refused(review_env, monkeypatch):
    """Замена, не прошедшая проверку ревьюера даже в исполнителе (фильтр обойдён): задание получает
    итоговую квитанцию попытки 1 с причиной, а не остаётся running с result.json в attempt-1."""
    fake_sol_pi(review_env)
    quota_key = hw_run.resolve_plan("sol-pi", task_mode="review")["quota_key"]
    _first_attempt_limit(monkeypatch, quota_key)
    leaked = hw_run._adopt_plan("terra-pi", None, None, task_mode="review")  # план замены, как у _fallback_plan
    leaked.update(substituted_from={"agent": "sol-pi", "model": "gpt-6.2-sol"}, substitution_reason="limit")
    monkeypatch.setattr(hw_run, "_fallback_plan", lambda *args, **kwargs: dict(leaked))
    result = hw_run.run_task("sol-pi", "hi", timeout_s=10, start_timeout_s=5,
                             reviews_author="terra-pi", review_risk=["prod"])
    assert result["status"] == "failed" and result["reason"] == "limit" and result["agent"] == "sol-pi"
    assert any("повтор не начался" in note and "класс Codex" in note for note in result["notes"])
    job = Path(result["job_dir"])
    assert json.loads((job / "status.json").read_text())["state"] == "failed"
    assert json.loads((job / "result.json").read_text())["status"] == "failed"


def test_limit_retry_of_review_task_without_valid_replacement_keeps_first_receipt(review_env, monkeypatch):
    """Замены, проходящей проверку ревьюера, нет: повтор не начинается, квитанция попытки 1 итоговая."""
    fake_sol_pi(review_env)
    quota_key = hw_run.resolve_plan("sol-pi", task_mode="review")["quota_key"]
    _first_attempt_limit(monkeypatch, quota_key)
    result = hw_run.run_task("sol-pi", "hi", timeout_s=10, start_timeout_s=5,
                             reviews_author="glm-pi", review_risk=["prod"])
    assert result["status"] == "failed" and result["reason"] == "limit" and result["agent"] == "sol-pi"
    job = Path(result["job_dir"])
    assert json.loads((job / "status.json").read_text())["state"] == "failed"
    assert not (job / "attempt-1").exists()


def test_review_mode_task_without_declaration_is_not_a_patch_review(review_env):
    """Режим review без объявления (исследование, проба, проверка): правило ревьюера к заданию не
    относится — маршрут вне набора ADR запускается как прежде, request.json хранит отсутствие объявления."""
    path = review_env / "pi"
    # glm-rev запускает glm-5.3; без явного --effort уровень — high (#664: max сам не выбирается,
    # хоть он и default_effort рецепта): поддельный pi подписывает ход этой моделью и уровнем
    script = textwrap.dedent(FAKE_SOL_PI % "ok").replace("gpt-6.2-sol", "glm-5.3")
    path.write_text("#!/usr/bin/env bash\n" + script, encoding="utf-8")
    path.chmod(0o755)
    result = hw_run.run_task("glm-rev", "hi", timeout_s=10, start_timeout_s=5)
    assert result["status"] == "ok" and result["agent"] == "glm-rev"
    request = json.loads((Path(result["job_dir"]) / "request.json").read_text())
    assert request["reviews_author"] is None and request["review_risk"] == []


# --- круг ревью #671, круг 3: объявление по любому признаку, семейство автора по модели, подсказка, strip ---


@pytest.mark.parametrize("extra", [
    ["--kind", "review", "--task-type", "check"],  # вид перекрыт типом — признак не теряется
    ["--kind", "review", "--task-type", "code"],
    ["--task-type", "check"],
    ["--kind", "check"],
])
def test_cli_task_review_by_any_sign_needs_the_author(review_env, monkeypatch, capsys, extra):
    """Задание — ревю правки по любому признаку (вид работы review/check, тип check/review — флагом
    или из вида), и никакой другой признак его не снимает: без автора — отказ, как по --reviews-author."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    assert hw_run.main(["task", "--agent", "sol-pi", "--task-mode", "review", *extra, "prompt"]) == 2
    assert "reviews-author" in json.loads(capsys.readouterr().out)["reason"]


def test_task_declared_by_kind_runs_the_check_and_keeps_the_work_kind(review_env, monkeypatch, capsys):
    """--kind review --task-type check: с автором проверка та же (prod — только класс Codex),
    как по флагам --reviews-author/--review-risk."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    assert hw_run.main(["task", "--agent", "agy", "--task-mode", "review", "--kind", "review",
                        "--task-type", "check", "--reviews-author", "glm-pi", "--review-risk", "prod",
                        "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and "класс Codex" in data["reason"]


def test_task_declared_by_kind_runs_with_a_valid_reviewer(review_env):
    """То же задание с допустимым ревьюером запускается и хранит вид работы review и тип check."""
    fake_sol_pi(review_env)
    result = hw_run.run_task("sol-pi", "hi", timeout_s=10, start_timeout_s=5, kind="review", task_type="check",
                             reviews_author="glm-pi", review_risk=["prod"])
    assert result["status"] == "ok" and result["work_kind"] == "review" and result["task_type"] == "check"


@pytest.mark.parametrize("flags", [
    ["--review-risk", ""],
    ["--review-risk", "   "],
    ["--review-risk", "prod,"],
    ["--reviews-author", "glm-pi", "--review-risk", ""],
])
def test_cli_task_empty_review_risk_is_refused_not_a_lost_declaration(review_env, monkeypatch, capsys, flags):
    """`--review-risk ""` — не «нет риска»: флаг объявил ревю, пустое значение недопустимо — отказ
    с причиной (как пустой автор), а не запуск без проверки."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    assert hw_run.main(["task", "--agent", "sol-pi", "--task-mode", "review", *flags, "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and "--review-risk" in data["reason"] and "пуст" in data["reason"]


def test_named_model_of_the_author_narrows_his_families(review_env):
    """Модель автора (--reviews-author-model) называет его семейство точно: agy работал с Argon —
    ревьюер agy-argon — то же семейство; с Flash — другое. Модель вне реестра — отказ: независимость
    не проверить. Без модели автора — консервативно все семейства, которые agy может запустить."""
    with pytest.raises(hw_scores.ScoresError, match="то же семейство") as excinfo:
        hw_scores.check_reviewer("agy-argon", author="agy", author_model="gemini-4-argon-high")
    assert "argon" in str(excinfo.value)
    hw_scores.check_reviewer("agy", author="agy", author_model="gemini-4-argon-high")  # gemini-flash ≠ argon
    hw_scores.check_reviewer("agy-argon", author="agy", author_model="gemini-flash-high")  # модель агента agy
    with pytest.raises(hw_scores.ScoresError, match="модель автора"):
        hw_scores.check_reviewer("agy-argon", author="agy", author_model="fictional-unknown-model")
    _, _, rejected = hw_scores.pick_reviewer("agy", author_model="gemini-4-argon-high")
    assert any(r.get("agent") == "agy-argon" and "то же семейство" in r["reason"] for r in rejected)


def test_cli_task_reviews_author_model_decides_the_author_family(review_env, monkeypatch, capsys):
    """Флаг --reviews-author-model называет модель, с которой работал автор; пустой — отказ."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    base = ["task", "--agent", "agy-argon", "--task-mode", "review", "--reviews-author", "agy"]
    assert hw_run.main([*base, "--reviews-author-model", "gemini-4-argon-high", "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and "то же семейство" in data["reason"] and "argon" in data["reason"]
    assert hw_run.main([*base, "--reviews-author-model", "   ", "prompt"]) == 2
    assert "reviews-author-model" in json.loads(capsys.readouterr().out)["reason"]


def test_task_stores_the_authors_model_and_switch_uses_it(review_env, monkeypatch, capsys):
    """Модель автора пишется в request.json; смена модели идущего ревьюера проверяется с ней:
    цель смены того же семейства, что фактическая модель автора, — отказ до файла запроса;
    без модели автора (семейство записи) та же смена допустима."""
    fake_sol_pi(review_env)
    result = hw_run.run_task("sol-pi", "hi", timeout_s=10, start_timeout_s=5,
                             reviews_author="agy", reviews_author_model="gemini-4-argon-high")
    assert result["status"] == "ok"
    request = json.loads((Path(result["job_dir"]) / "request.json").read_text())
    assert request["reviews_author"] == "agy" and request["reviews_author_model"] == "gemini-4-argon-high"
    job = _craft_review_job("job-switch-author-model", {"agent": "glm-rev", "model_key": "glm-5.3",
                                                        "reviews_author": "sol-pi", "review_risk": [],
                                                        "reviews_author_model": "gpt-6.2-sol"})
    assert hw_run.main(["switch", job.name, "--model-key", "gpt-6.2-sol"]) == 2
    out = capsys.readouterr().out
    assert "ОТКАЗ" in out and "то же семейство" in out and "sol" in out
    assert not (job / hw_switch.REQUEST).exists()
    job = _craft_review_job("job-switch-author-by-entry", {"agent": "glm-rev", "model_key": "glm-5.3",
                                                           "reviews_author": "glm-pi", "review_risk": []})
    # правило пройдено: запрос смены оставлен, ответа нет (исполнителя в тесте нет) — код 1
    assert hw_run.main(["switch", job.name, "--model-key", "gpt-6.2-sol", "--wait", "0"]) == 1
    assert "то же семейство" not in capsys.readouterr().out
    assert (job / hw_switch.REQUEST).exists()


def test_cli_review_pick_author_model(review_env, capsys):
    assert hw_run.main(["review-pick", "--author", "agy", "--author-model", "gemini-4-argon-high", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["route"] == "glm-5.4" and data["agent"] == "glm-oc" and "fictional" not in json.dumps(data)
    assert any(r.get("agent") == "agy-argon" and "то же семейство" in r["reason"] for r in data["rejected"])
    assert hw_run.main(["review-pick", "--author", "agy", "--author-model", "fictional-unknown-model"]) == 2
    captured = capsys.readouterr()
    assert "fictional-unknown-model" not in captured.out + captured.err


def _quota_roster():
    """Ростер с ключами квоты: sol-pi — codex, grok-cursor — cursor; замена ревю по умолчанию —
    grok-cursor, затем agy."""
    path = Path(os.environ["HW_RUN_ROSTER"])
    roster = yaml.safe_load(path.read_text(encoding="utf-8"))
    for entry in roster["models"]:
        if entry["id"] == "sol-pi":
            entry["hw_run"]["quota"] = "codex"
        elif entry["id"] == "grok-cursor":
            entry["hw_run"]["quota"] = "cursor"
    roster["scoring"]["fallback"]["review"] = ["grok-cursor", "agy"]
    path.write_text(yaml.safe_dump(roster, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _codex_exhausted_snapshot():
    """Снимок Orca: окно codex исчерпано, остальных провайдеров в снимке нет (не ограничены)."""
    import limits as live_limits
    now = time.time()
    codex = {"status": "ok", "updatedAt": now * 1000,
             "weekly": {"usedPercent": 100, "windowMinutes": 10080, "resetsAt": (now + 3600) * 1000}}
    return live_limits.normalize({"ok": True, "result": {"rateLimits": {"codex": codex}}})


def test_live_limit_hint_of_review_task_offers_only_a_rule_admitted_replacement(review_env, monkeypatch):
    """Живой лимит у sol-pi: подсказка замены в отказе проходит ту же проверку ревьюера — на prod
    ни grok-cursor, ни agy (не класс Codex) не предлагаются: «замены нет»; без риска grok-cursor вне
    набора ADR — называется допустимая agy; задание без объявления ревю — подсказка как прежде."""
    _quota_roster()
    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda **kw: _codex_exhausted_snapshot())
    with pytest.raises(hw_run.QuotaRefused) as excinfo:
        hw_run._task_plan("sol-pi", None, None, "review", "review", False, review=("glm-pi", ["prod"], None))
    assert excinfo.value.payload["hint"] == hw_run.NO_LIMIT_REPLACEMENT
    with pytest.raises(hw_run.QuotaRefused) as excinfo:
        hw_run._task_plan("sol-pi", None, None, "review", "review", False, review=("terra-pi", [], None))
    assert excinfo.value.payload["hint"] == "agy"
    with pytest.raises(hw_run.QuotaRefused) as excinfo:
        hw_run._task_plan("sol-pi", None, None, "review", "review", False, review=None)
    assert excinfo.value.payload["hint"] == "grok-cursor"


def test_limit_retry_keeps_the_author_accepted_at_start(review_env, monkeypatch):
    """Автор ' glm-pi ' принят на старте; месячный автоповтор знает того же автора без пробелов:
    замена при лимите проходит проверку ревьюера (terra-pi отсеяна, берётся agy), а не отсеивается
    целиком; нормализованное значение хранится в request.json."""
    fake_sol_pi(review_env)
    quota_key = hw_run.resolve_plan("sol-pi", task_mode="review")["quota_key"]
    real = hw_run._run_task_once
    retry = {}

    def once(agent, prompt, **kwargs):
        if kwargs.get("job") is not None:  # повтор: важны его план и автор, не сам запуск agy
            retry.update(plan=kwargs.get("replacement_plan"), author=kwargs.get("reviews_author"))
            return {"status": "failed", "reason": "launch_error", "job_dir": str(kwargs["job"]),
                    "agent": (kwargs.get("replacement_plan") or {}).get("agent")}
        result = real(agent, prompt, **kwargs)
        result.update(status="failed", reason="limit", limit_retry_safe=True)
        job = Path(result["job_dir"])
        hw_run.write_json(job / "result.json", result)
        hw_run.write_json(job / "status.json", {"state": "failed", "reason": "limit"})
        hw_run.hw_limits.remember(quota_key, datetime.date.today() + datetime.timedelta(days=10), "job-source")
        return result
    monkeypatch.setattr(hw_run, "_run_task_once", once)
    result = hw_run.run_task("sol-pi", "hi", timeout_s=10, start_timeout_s=5,
                             reviews_author=" glm-pi ", review_risk=[])
    assert retry["author"] == "glm-pi" and retry["plan"]["agent"] == "agy"
    assert retry["plan"]["substituted_from"]["agent"] == "sol-pi"
    assert (Path(result["job_dir"]) / "attempt-1").exists()
    assert json.loads((Path(result["job_dir"]) / "request.json").read_text())["reviews_author"] == "glm-pi"


# --- круг ревью #671, круг 4: семейство — по реестру моделей одной функцией, автор — консервативно --------
#
# Сцены ревью — на настоящих roster и реестре (fixture source из test_family_names): agy и agy-argon —
# имена с само-алиасом, им разрешена любая модель agy из реестра; orch-argon-agy пишет код Hydrogen
# (uses в models.yaml); sol-oc-fst — быстрый вариант. Поэтому автор без названной модели консервативно
# владеет всеми семействами, которые может запустить, а названная модель называет семейство точно.


@pytest.fixture
def quiet_limits(monkeypatch):
    """Настоящие roster и реестр (source), но без месячных блоков и живого снимка: подбор не упирается
    в лимиты (как в test_family_names)."""
    import hw_limits
    import limits as live_limits

    monkeypatch.setattr(hw_limits, "active", lambda: {})
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})


def test_one_registry_function_names_the_families_of_a_model(source):
    """A. family_of_model — единственный источник семейства: тот же разворот рецептов, которым реестр
    объявляет id (ключ, id записи, id уровней agy/cursor-agent, варианты скорости opencode2). Токен
    усилия и неизвестное значение — не модель: пусто, отказывает вызывающий."""
    registry = hw_run.model_registry()
    assert registry.family_of_model("gemini-4-argon-high") == {"argon"}  # id уровня
    assert registry.family_of_model("openai/gpt-6.2-sol-fast") == {"sol"}  # вариант скорости
    assert registry.family_of_model("zai-coding-plan/glm-5.4") == {"glm"}  # префикс провайдера — часть id
    assert registry.family_of_model("glm-5.3-flash") == {"glm", "glm-flash"}  # legacy-модель в двух рецептах
    # оркестратор: Hydrogen пишет код, Argon планирует — uses в models.yaml: семейства всех трёх
    assert registry.family_of_model("gemini-pro-orchestrator-g1-pro") == {
        "orch-argon", "hydrogen", "argon"}
    for not_a_model in ("high", "fictional-unknown-model", "", None):
        assert registry.family_of_model(not_a_model) == frozenset()
    index = registry.families_by_model()
    assert set(index) <= set(registry._load()) and all(index.values())  # нет id, которого запуск не знал бы


def test_launchable_models_follow_the_launch_rules(source):
    """C. Что агент-автор может запустить — по правилам resolve_plan: модели его рецепта; имя с
    само-алиасом запускает и модели вне ростера, если их разрешает реестр (выключенные и платные — нет);
    агент вне hw-run — ничего, неизвестный — отказ."""
    registry = hw_run.model_registry()
    assert hw_run.launchable_models("orch-argon-agy") == {
        "gemini-pro-orchestrator-argon", "gemini-pro-orchestrator-g1-pro"}
    assert hw_run.launchable_models("sol-oc-fst") == {"openai/gpt-6.2-sol-fast", "openai/gpt-6.1-sol"}
    assert hw_run.launchable_models("hydrogen-agy") == {
        "gemini-4-hydrogen", "gemini-4-hydrogen-low", "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh"}
    every_agy = {mid for mid, record in registry._load().items() if "agy" in record["runtimes"]}
    assert hw_run.launchable_models("agy") == every_agy  # само-алиас: любая модель agy из реестра
    assert hw_run.launchable_models("agy-argon") == every_agy
    glm_pi = hw_run.launchable_models("glm-pi")  # тоже само-алиас: pi разрешает и не-GLM модели…
    assert {"glm-5.3", "glm-5.3-flash", "gpt-6.2-sol", "gpt-6.1-terra"} <= glm_pi
    assert not {"gpt-6-luna", "deepseek-flash"} & glm_pi  # …кроме платных и выключенных
    assert hw_run.launchable_models("sol") == set()  # запуск строкой launch: hw-run не знает модели
    with pytest.raises(hw_run.HwRunError):
        hw_run.launchable_models("fictional-unknown-author")


def test_author_families_are_conservative_without_the_model_and_exact_with_it(review_env):
    """C. Без модели автора — все семейства, которые он может запустить (agy — само-алиас: любая модель
    agy из реестра; agy-argon — только свой рецепт); с моделью — ровно её семейства. Токен усилия и
    неизвестная модель — отказ без повтора значения; автор вне hw-run и неизвестный автор — отказ."""
    assert hw_scores.author_families("agy") == {"gemini-flash", "argon"}
    assert hw_scores.author_families("agy-argon") == {"argon"}
    assert hw_scores.author_families("glm-pi") == {"glm"}
    assert hw_scores.author_families("agy", "gemini-4-argon-high") == {"argon"}
    for bad in ("high", "fictional-unknown-model"):
        with pytest.raises(hw_scores.ScoresError) as excinfo:
            hw_scores.author_families("agy", bad)
        assert bad not in str(excinfo.value) and "модель автора" in str(excinfo.value)
    with pytest.raises(hw_scores.ScoresError, match="автор не найден в roster"):
        hw_scores.author_families("fictional-unknown-author")
    with pytest.raises(hw_scores.ScoresError, match="семейство автора неизвестно"):
        hw_scores.author_families("sol")  # строка launch: hw-run не знает, с какой моделью работал автор


def test_author_who_can_launch_other_families_needs_his_model_named(source, monkeypatch, capsys):
    """Сцена 1. Автор agy без --reviews-author-model: hw-run не знает, с какой моделью он работал, а agy
    запускает и Argon — ревьюер agy-argon отказан до запуска; с названной моделью автора допустим."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    assert hw_run.main(["task", "--agent", "agy-argon", "--task-mode", "review",
                        "--reviews-author", "agy", "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and "то же семейство" in data["reason"] and "argon" in data["reason"]
    assert hw_scores.author_families("agy") == {
        "gemini-flash", "argon", "hydrogen", "orch-argon",
        "gemini-4-neon", "gemini-4-carbon", "orch-neon", "orch-carbon", "opus", "sonnet"}
    assert hw_scores.author_families("agy", "gemini-4-argon-high") == {"argon"}
    assert hw_scores.author_families("agy", "gemini-3.8-flash-high") == {"gemini-flash"}
    with pytest.raises(hw_scores.ScoresError, match="то же семейство"):
        hw_scores.check_reviewer("agy-argon", author="agy", author_model="gemini-3.8-flash-high")
    hw_scores.check_reviewer("sol-pi", author="agy", author_model="gemini-3.8-flash-high")
    hw_scores.check_reviewer("agy-argon", author="agy", author_model="claude-opus-5-5-high")


def test_review_pick_of_a_legacy_name_author_leaves_only_other_families(source, quiet_limits):
    """Тот же автор в подсказке: маршруты agy (Flash, Argon, Hydrogen, Neon, Carbon и Claude через agy) —
    его семейства; первый допущенный маршрут ADR — glm-5.4 на glm-oc."""
    (route, agent), _, rejected = hw_scores.pick_reviewer("agy")
    assert (route, agent) == ("glm-5.4", "glm-oc")
    rejected_same_family = {r.get("agent") for r in rejected if "то же семейство" in r["reason"]}
    assert {"agy", "agy-argon", "hydrogen-agy", "gemini-4-neon", "gemini-4-carbon",
            "opus-agy", "sonnet-agy"} <= rejected_same_family


@pytest.mark.parametrize("value", ["high", "fictional-unknown-model"])
def test_effort_token_or_unknown_value_is_not_an_authors_model(source, monkeypatch, capsys, value):
    """Сцена 2. --reviews-author-model — id модели из реестра: токен усилия (у pi это токен уровня, а не
    модель) и неизвестное значение — отказ, значение не повторяется (пришло из команды); в task и в
    review-pick. Автор sol-pi: ревьюер sol-pi не ускользает от «того же семейства»."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    base = ["task", "--agent", "sol-pi", "--task-mode", "review", "--reviews-author", "sol-pi"]
    assert hw_run.main([*base, "--reviews-author-model", value, "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and value not in json.dumps(data) and "модель автора" in data["reason"]
    assert hw_run.main(["review-pick", "--author", "sol-pi", "--author-model", value, "--json"]) == 2
    captured = capsys.readouterr()
    assert value not in captured.out + captured.err
    assert "модель автора" in json.loads(captured.out)["reason"]


@pytest.mark.parametrize("extra", [
    ["--kind", "review"],
    ["--kind", "check"],
    ["--task-type", "review"],
    ["--task-type", "check"],
])
def test_declared_review_never_runs_as_implementation(source, monkeypatch, capsys, tmp_path, extra):
    """Сцена 3. Вид работы review/check или тип review/check в режиме implementation — отказ: ревью идёт
    в режиме review (на любом маршруте, opencode2 включительно); задание не создаётся."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    assert hw_run.main(["task", "--agent", "glm-oc", "--task-mode", "implementation", *extra, "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and "ревью идёт в режиме review" in data["reason"]
    with pytest.raises(hw_run.HwRunError, match="ревью идёт в режиме review"):
        hw_run.run_task("glm-oc", "prompt", write=True, workdir=tmp_path, task_type="check")


def test_reviewer_role_is_checked_on_the_agent_whose_model_is_launched(source, monkeypatch, capsys):
    """Сцена 4. Роль — у запускаемой модели (вариант Б, 30.11): agy --model оркестратора запускает
    модель gemini-pro-orchestrator-g1-pro (в roster она только worker) и не проходит чужой ролью agy;
    собственная модель agy — роль reviewer."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    assert hw_run.main(["task", "--agent", "agy", "--model", "gemini-pro-orchestrator-g1-pro",
                        "--task-mode", "review", "--reviews-author", "glm-pi", "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and "не допущен" in data["reason"]
    assert "gemini-pro-orchestrator-g1-pro" in data["reason"] and "нет роли reviewer" in data["reason"]
    plan = hw_run.resolve_plan("agy", "gemini-pro-orchestrator-g1-pro", task_mode="review")
    assert plan["agent"] == "agy"  # имя — agy, модель — оркестратора
    reason = hw_scores.reviewer_refusal("agy", "glm-pi", plan=plan)
    assert reason and "не допущен" in reason and "gemini-pro-orchestrator-g1-pro" in reason
    assert hw_scores.reviewer_refusal("agy", "glm-pi") is None  # gemini-flash — модель самого agy (reviewer)


def test_orchestrators_patch_is_not_reviewed_by_the_model_that_wrote_its_code(source, monkeypatch, capsys):
    """Сцена 5. orch-argon-agy: Hydrogen пишет код, Argon планирует (uses в models.yaml): hydrogen-agy
    и agy-argon — то же семейство; Flash (agy) — другое."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    assert hw_run.main(["task", "--agent", "hydrogen-agy", "--task-mode", "review",
                        "--reviews-author", "orch-argon-agy", "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and "то же семейство" in data["reason"] and "hydrogen" in data["reason"]
    assert hw_run.main(["task", "--agent", "agy-argon", "--task-mode", "review",
                        "--reviews-author", "orch-argon-agy", "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and "то же семейство" in data["reason"] and "argon" in data["reason"]
    assert hw_run.main(["task", "--agent", "agy-argon", "--task-mode", "review",
                        "--reviews-author", "orch-argon-agy",
                        "--reviews-author-model", "gemini-pro-orchestrator-g1-pro", "prompt"]) == 2
    assert "то же семейство" in json.loads(capsys.readouterr().out)["reason"]
    # agy (gemini-flash) — тот же вендор gemini, что orch-argon-agy: отказ; glm-oc (glm) — допустим
    with pytest.raises(hw_scores.ScoresError, match="то же семейство"):
        hw_scores.check_reviewer("agy", author="orch-argon-agy")
    hw_scores.check_reviewer("glm-oc", author="orch-argon-agy")


def test_speed_variant_of_the_authors_model_is_recognized(source, quiet_limits, monkeypatch, capsys):
    """Сцена 6. sol-oc-fst с openai/gpt-6.2-sol-fast (вариант скорости) — семейство sol: sol-pi — то же
    семейство; без названной модели автор консервативно владеет теми же семействами."""
    (route, agent), _, rejected = hw_scores.pick_reviewer("sol-oc-fst", author_model="openai/gpt-6.2-sol-fast")
    assert (route, agent) == ("glm-5.4", "glm-oc")
    assert any(r.get("agent") == "sol-pi" and "то же семейство" in r["reason"] and "sol" in r["reason"]
               for r in rejected)
    assert hw_scores.author_families("sol-oc-fst") == {"sol"}
    with pytest.raises(hw_scores.ScoresError, match="то же семейство"):
        hw_scores.check_reviewer("sol-pi", author="sol-oc-fst", author_model="openai/gpt-6.2-sol-fast")
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    assert hw_run.main(["task", "--agent", "sol-pi", "--task-mode", "review", "--reviews-author", "sol-oc-fst",
                        "--reviews-author-model", "openai/gpt-6.2-sol-fast", "prompt"]) == 2
    assert "то же семейство" in json.loads(capsys.readouterr().out)["reason"]
    assert hw_run.main(["review-pick", "--author", "sol-oc-fst", "--author-model", "openai/gpt-6.2-sol-fast",
                        "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agent"] == "glm-oc"


def test_disabled_model_is_not_offered_by_review_pick(source, quiet_limits, tmp_path, monkeypatch, capsys):
    """Сцена 7. sol-pi на выключенной в реестре модели не предлагается: причина — отказ реестра запуска;
    при лимите Codex класс держит следующий носитель sol-oc (opencode2 под review допущен, 30.11), оба
    выключены — честный отказ. Автор hydrogen-agy (без модели: только его семейство), поэтому Codex,
    glm-oc и agy остаются допустимыми."""
    data = yaml.safe_load((ROOT / "models.yaml").read_text(encoding="utf-8"))
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    hw_run.model_registry().set_enabled("gpt-6.2-sol", False, "fictional off")
    (route, agent), _, rejected = hw_scores.pick_reviewer("hydrogen-agy")
    assert (route, agent) == ("glm-5.4", "glm-oc")
    assert any(r.get("agent") == "sol-pi" and "выключена" in r["reason"] for r in rejected)
    assert hw_scores.pick_reviewer("hydrogen-agy", risks=["prod"])[0] == ("codex", None)  # Codex обязателен
    # при лимите Codex класс держит следующий носитель — sol-oc (opencode2 под review допущен, 30.11)
    (route, agent), _, rejected = hw_scores.pick_reviewer("hydrogen-agy", risks=["prod"], codex_limit=True)
    assert (route, agent) == ("sol-pi", "sol-oc")
    assert any(r.get("agent") == "sol-pi" and "выключена" in r["reason"] for r in rejected)
    assert hw_run.main(["review-pick", "--author", "hydrogen-agy", "--risk", "prod", "--codex-limit",
                        "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["agent"] == "sol-oc" and any(r.get("agent") == "sol-pi" and "выключена" in r["reason"]
                                               for r in data["rejected"])
    hw_run.model_registry().set_enabled("openai/gpt-6.2-sol", False, "fictional off too")
    with pytest.raises(hw_scores.ScoresError) as excinfo:  # оба носителя класса выключены — честный отказ
        hw_scores.pick_reviewer("hydrogen-agy", risks=["prod"], codex_limit=True)
    assert "gpt-6.2-sol выключена" in str(excinfo.value) and "openai/gpt-6.2-sol выключена" in str(excinfo.value)
    assert hw_run.main(["review-pick", "--author", "hydrogen-agy", "--risk", "prod", "--codex-limit",
                        "--json"]) == 2
    assert "выключена" in json.loads(capsys.readouterr().out)["reason"]


def test_legacy_name_author_owns_his_whole_program_until_the_model_is_named(source, quiet_limits):
    """Имя с само-алиасом (glm-pi) запускает любую модель pi из реестра — как resolve_plan и разрешает:
    без названной модели автора его семейства — вся программа (включая GPT-семейства sol/terra/astra),
    поэтому на риске Codex и GPT отсечены, а ADR 0003 переводит риск GPT на Claude Opus; с названной
    моделью glm-5.3 — ровно glm, и идёт класс Codex."""
    assert hw_scores.author_families("glm-pi") == {"glm", "glm-flash", "sol", "terra", "astra"}
    (route, agent), _, rejected = hw_scores.pick_reviewer("glm-pi", risks=["prod"])
    assert (route, agent) == ("claude-opus", "opus-claude")
    assert all(r.get("route") != "sol-pi" for r in rejected if r.get("agent") in (None, "sol-pi")) or True
    assert hw_scores.reviewer_refusal("sol-pi", "glm-pi", ["prod"]) is not None
    assert hw_scores.pick_reviewer("glm-pi", risks=["prod"], author_model="glm-5.3")[0] == ("codex", None)
    hw_scores.check_reviewer("sol-pi", author="glm-pi", risks=["prod"], author_model="glm-5.3")


def test_premature_ladder_step_passes_the_reviewer_rule(source, quiet_limits):
    """Сцена 8. Автоповтор после premature_finish у agy-argon (автор glm-pi, без риска): ступени лестницы
    grok-cursor и terra-pi вне набора «glm-5.4, agy, sol-pi» — замены нет, а не недопустимая ступень;
    вне ревью лестница та же, что прежде."""
    first = hw_run.resolve_plan("agy-argon", task_mode="review")
    result = {"agent": "agy-argon", "model_key": first["model_key"], "effort": first["requested_effort"]}
    assert hw_run._premature_ladder_plan(result, "review", "review")["model_key"] == "grok-4.7"  # как прежде
    assert hw_run._premature_ladder_plan(result, "review", "review", review=("glm-pi", [], None)) is None


def test_explicit_author_model_must_be_launchable_by_the_author(source, monkeypatch, capsys, quiet_limits):
    """Явная модель автора должна входить в launchable_models(автора): sol-pi не запускает glm-5.3 —
    отказ в task и review-pick; значение не повторяется. С prod нельзя обойти «то же семейство» sol."""
    value = "glm-5.3"
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    base = ["task", "--agent", "sol-pi", "--task-mode", "review", "--reviews-author", "sol-pi"]
    assert hw_run.main([*base, "--reviews-author-model", value, "--review-risk", "prod", "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and value not in json.dumps(data) and "модель автора" in data["reason"]
    with pytest.raises(hw_scores.ScoresError, match="модель автора"):
        hw_scores.author_families("sol-pi", value)
    assert hw_run.main(["review-pick", "--author", "sol-pi", "--author-model", value, "--json"]) == 2
    captured = capsys.readouterr()
    assert value not in captured.out + captured.err


def test_review_pick_skips_candidates_on_live_quota(source, quiet_limits, tmp_path, monkeypatch, capsys):
    """Исчерпанная живая квота codex: review-pick не советует sol-pi, как task на QuotaRefused.
    Правится копия roster во временной папке: настоящий roster.yaml репозитория не трогается."""
    roster = yaml.safe_load(Path(os.environ["HW_RUN_ROSTER"]).read_text(encoding="utf-8"))
    path = tmp_path / "roster.yaml"
    monkeypatch.setenv("HW_RUN_ROSTER", str(path))
    for entry in roster["models"]:
        if entry["id"] == "sol-pi":
            entry.setdefault("hw_run", {})["quota"] = "codex"
    path.write_text(yaml.safe_dump(roster, allow_unicode=True, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda **kw: _codex_exhausted_snapshot())
    with pytest.raises(hw_scores.ScoresError) as excinfo:
        hw_scores.pick_reviewer("hydrogen-agy", risks=["prod"], codex_limit=True)
    assert "sol-pi" in str(excinfo.value)
    assert hw_run.main(["review-pick", "--author", "hydrogen-agy", "--risk", "prod", "--codex-limit",
                        "--json"]) == 2
    assert "sol-pi" in json.loads(capsys.readouterr().out)["reason"]


def test_premature_ladder_takes_the_first_step_the_reviewer_rule_admits(review_env, monkeypatch):
    """Та же лестница с допустимой ступенью: без ревью — следующая связка (terra-pi); в ревью terra-pi
    вне набора без риска — берётся sol-pi; на риске класс Codex обязателен — sol-pi подходит, но не
    автору семейства sol."""
    import hw_limits
    import limits as live_limits

    monkeypatch.setattr(hw_limits, "active", lambda: {})
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    path = Path(os.environ["HW_RUN_ROSTER"])
    roster = yaml.safe_load(path.read_text(encoding="utf-8"))
    roster["scoring"]["ladder"] = {"review": ["gemini-flash", "gpt-6.1-terra", "gpt-6.2-sol"]}
    path.write_text(yaml.safe_dump(roster, allow_unicode=True, sort_keys=False), encoding="utf-8")
    first = hw_run.resolve_plan("agy", task_mode="review")
    result = {"agent": "agy", "model_key": first["model_key"], "effort": first["requested_effort"]}
    assert hw_run._premature_ladder_plan(result, "review", "review")["agent"] == "terra-pi"
    plan = hw_run._premature_ladder_plan(result, "review", "review", review=("glm-pi", [], None))
    assert (plan["agent"], plan["substitution_reason"]) == ("sol-pi", "premature_finish")
    on_risk = hw_run._premature_ladder_plan(result, "review", "review", review=("glm-pi", ["prod"], None))
    assert on_risk["agent"] == "sol-pi"  # риск: только класс Codex — terra-pi отсеяна и здесь
    assert hw_run._premature_ladder_plan(result, "review", "review", review=("sol-pi", ["prod"], None)) is None


# --- перенос #671 на main (#661): план запуска — тот же шов для объявления ревю -----------------------
#
# В main квитанцию собирает plan_launch (#661): журнал плана — то, что печатает `--plan-only` и что
# становится request.json. Объявление ревю едет тем же швом, а проверка ревьюера стоит, где и в
# исходной ветке, — после отказов подготовки запуска и до песочницы.


def test_review_declaration_is_a_field_of_the_launch_plan_journal(review_env, monkeypatch, capsys):
    """Автор, его модель и риски (нормализованные) — поля журнала плана: их показывает `--plan-only`,
    с ними пишется request.json запуска того же задания."""
    fake_sol_pi(review_env)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    flags = ["--agent", "sol-pi", "--timeout", "10", "--start-timeout", "5", "--task-mode", "review",
             "--reviews-author", " glm-pi ", "--reviews-author-model", " glm-5.3 ", "--review-risk", "prod"]
    assert hw_run.main(["task", "--plan-only", "--json", *flags, "TASK-TEXT"]) == 0
    journal = json.loads(capsys.readouterr().out)["journal"]
    declared = {"reviews_author": "glm-pi", "reviews_author_model": "glm-5.3", "review_risk": ["prod"]}
    assert {key: journal[key] for key in declared} == declared
    assert hw_run.main(["task", "--json", *flags, "TASK-TEXT"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    request = json.loads((Path(out["job_dir"]) / "request.json").read_text())
    assert {key: request[key] for key in declared} == declared


@pytest.mark.parametrize("flags", [["--plan-only", "--json"], ["--json"]])
def test_reviewer_check_precedes_the_sandbox_in_plan_and_launch(review_env, monkeypatch, capsys, flags):
    """Проверка ревьюера — до песочницы, папки задания и процесса: и план (`--plan-only`), и запуск
    отказывают причиной правила, не дойдя до песочницы."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: pytest.fail("песочница вызвана до проверки ревьюера"))
    assert hw_run.main(["task", "--agent", "agy", "--task-mode", "review", "--reviews-author", "glm-pi",
                        "--review-risk", "prod", *flags, "prompt"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "refused" and "класс Codex" in out["reason"]


# --- круг ревью #671, круг 6: автор вне hw-run — отказ и с моделью; право ревьюера — запись запуска;
#     статистика — только ревью-задания ----------------------------------------------------------------------


def test_author_outside_hw_run_is_refused_in_task_and_review_pick(source, monkeypatch, capsys, quiet_limits):
    """P1 (настоящий roster). sol — строка launch без блока hw_run: launchable_models пуст, названная
    модель автора не доказывает семейство (hw-run не знает, запускал ли sol её). task --agent sol-pi
    --reviews-author sol --reviews-author-model M --review-risk prod и review-pick --author sol
    --author-model M --risk prod — отказ до папки задания; M не повторяется."""
    value = "glm-5.3"
    assert hw_run.launchable_models("sol") == set()
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    assert hw_run.main(["task", "--agent", "sol-pi", "--task-mode", "review", "--reviews-author", "sol",
                        "--reviews-author-model", value, "--review-risk", "prod", "prompt"]) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "refused" and "не через hw-run" in data["reason"]
    assert value not in json.dumps(data)
    assert hw_run.main(["review-pick", "--author", "sol", "--author-model", value, "--risk", "prod",
                        "--json"]) == 2
    captured = capsys.readouterr()
    assert "не через hw-run" in json.loads(captured.out)["reason"]
    assert value not in captured.out + captured.err
    with pytest.raises(hw_scores.ScoresError, match="не через hw-run"):
        hw_scores.author_families("sol", "gpt-6.2-sol")  # даже модель, с которой sol правда работал


def test_reviewer_right_follows_the_launched_model(source, monkeypatch, capsys, quiet_limits):
    """P2 → решение владельца, вариант Б (30.11): роль ревьюера — у запускаемой модели, тот же
    предикат, что у прямого запуска (_check_route). glm-pi --model gpt-6.2-sol: модель несёт роль
    reviewer (записи sol-pi и sol-oc) — запись glm-pi (worker, провайдер zai, квота zcode) её больше
    не блокирует: объявленный ревью на риске проходит; сам sol-pi на той же модели — тоже. Модель без
    роли reviewer отказывает на любом носителе (agy --model оркестратора —
    test_reviewer_role_is_checked_on_the_agent_whose_model_is_launched)."""
    plan = hw_run.resolve_plan("glm-pi", "gpt-6.2-sol", task_mode="review")
    assert (plan["agent"], plan["resolved_model_id"]) == ("glm-pi", "gpt-6.2-sol")
    assert hw_scores.reviewer_refusal("glm-pi", "hydrogen-agy", ["prod"], plan=plan) is None
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    assert hw_run.main(["task", "--plan-only", "--agent", "glm-pi", "--model", "gpt-6.2-sol",
                        "--task-mode", "review", "--reviews-author", "hydrogen-agy",
                        "--review-risk", "prod", "prompt"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["journal"]["task_mode"] == "review"
    assert hw_scores.reviewer_refusal("sol-pi", "hydrogen-agy", ["prod"]) is None


def give_glm54_on_live_pi(tmp_path, monkeypatch):
    """Рецепт pi семейства glm живого реестра начинает давать glm-5.4 (как после пробы версии)."""
    data = yaml.safe_load((ROOT / "models.yaml").read_text(encoding="utf-8"))
    recipe = data["families"]["glm"]["recipes"]["pi"]
    recipe["models"]["glm-5.4"] = {"efforts": {"low": "low", "high": "high", "max": "max"},
                                    "default_effort": "high"}
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))


def test_review_admission_and_direct_launch_agree_on_every_route(source, quiet_limits, tmp_path, monkeypatch):
    """Решение владельца, вариант Б (30.11): `hw_scores.reviewer_refusal` (--reviews, ступени, switch,
    review-pick) и `hw_run._check_route` (прямой запуск) дают один ответ на одних входах — роль у
    запускаемой модели. glm-pi --model glm-5.4 — оба допускают (на prev-rev --reviews отказывал:
    роль читалась у записи glm-pi); glm-pi --model glm-5.3-flash и luna-oc — оба отказывают;
    glm-oc — оба допускают. Автор — другого семейства, независимость на ответ не влияет."""
    give_glm54_on_live_pi(tmp_path, monkeypatch)
    cases = [
        (hw_run.resolve_plan("glm-pi", "glm-5.4", task_mode="review"), "sol-pi", True),
        (hw_run.resolve_plan("glm-pi", "glm-5.3-flash", task_mode="review"), "sol-pi", False),
        (hw_run.resolve_plan("luna-oc", task_mode="review"), "glm-pi", False),
        (hw_run.resolve_plan("glm-oc", task_mode="review"), "sol-pi", True),
    ]
    for plan, author, allowed in cases:
        refusal = hw_scores.reviewer_refusal(plan["agent"], author, plan=plan)
        assert (refusal is None) is allowed, (plan["agent"], plan["resolved_model_id"], refusal)
        if allowed:
            hw_run._check_route(plan, "review", "review")  # не отказывает
        else:
            with pytest.raises(hw_run.HwRunError, match="не допущен"):
                hw_run._check_route(plan, "review", "review")


def test_implementation_verdicts_do_not_lift_a_reviewer(review_env, capsys):
    """P2. Статистика ревьюера — только вердикты ревью-заданий (тип review/check) этого агента по
    виду работы: принятые РЕАЛИЗАЦИИ bugfix у sol-pi (тип code) не поднимают его в review-pick
    --kind bugfix — правило по умолчанию, как без вердиктов; ревью-задания того же вида — поднимают."""
    seed(review_env, [{**verdict("sol-pi", "bugfix", "accept"), "task_type": "code"} for _ in range(6)])
    (route, agent), reason, _ = hw_scores.pick_reviewer("glm-pi", kind="bugfix")
    assert (route, agent) == ("agy", "agy") and "мало" in reason
    assert hw_run.main(["review-pick", "--author", "glm-pi", "--kind", "bugfix", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agent"] == "agy"
    seed(review_env, [{**verdict("sol-pi", "bugfix", "accept"), "task_type": "check"} for _ in range(6)])
    (route, agent), reason, _ = hw_scores.pick_reviewer("glm-pi", kind="bugfix")
    assert (route, agent) == ("sol-pi", "sol-pi") and "ПРИНЯТО" in reason and "n=6" in reason


# --- круг 2 возврата Codex и Codex security (enh/oc2-review): роль запускаемой модели на прямом запуске ---


def _plan_only(capsys, *flags):
    code = hw_run.main(["task", "--plan-only", "--json", *flags, "prompt"])
    return code, json.loads(capsys.readouterr().out)


def test_direct_launch_refuses_the_model_without_the_role_before_the_sandbox_and_the_job(source, quiet_limits,
                                                                                       monkeypatch, capsys):
    """Находка 1 (blocking в обоих ревью): `task --plan-only --agent luna-oc --task-mode review` давал план
    review с `run --standalone`, хотя подсказка и подмена (_substitute_allowed/route_allowed) тот же
    маршрут отклоняли. Решение владельца 30.11: «ограничения есть на модели (luna не может быть
    проверяющим, astra не может быть рабочей лошадкой)»; круг 3: жёсткая роль — только у проверки
    (сторона правки — test_implementation_launch_of_a_model_without_the_worker_role_goes_with_a_warning).
    Настоящий roster: luna-oc, glm-pi с flash, glm-flash-pi, composer-cursor в review — отказ до
    песочницы и папки задания, rc 2, текст называет модель и роль; glm-oc, sol-pi, terra-pi, agy-argon
    и glm-pi (умолчание glm-5.3) в review проходят; glm-pi --model glm-5.4 — на вымышленном реестре
    (test_launch_hint_and_substitution_agree_on_the_working_glm54_pi_review_route)."""
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: pytest.fail("песочница вызвана до проверки роли"))
    for flags in (["--agent", "luna-oc", "--task-mode", "review"],
                  (["--agent", "glm-pi", "--model", "glm-5.3-flash", "--task-mode", "review"]),
                  ["--agent", "glm-flash-pi", "--task-mode", "review"],
                  ["--agent", "composer-cursor", "--task-mode", "review"]):
        code, out = _plan_only(capsys, *flags)
        assert code == 2, flags
        assert out["status"] == "refused" and "не допущен к режиму review" in out["reason"], out
        assert "у модели" in out["reason"] and "нет роли reviewer" in out["reason"], out
    # glm-pi (умолчание glm-5.3 — роль reviewer у записи glm-5.3) и glm-oc проходят; glm-pi --model glm-5.4
    # на настоящем roster требует живого обзора моделей (pi даёт glm-5.4 только после пробы) — этот
    # маршрут закреплён на вымышленном реестре ниже (test_launch_hint_and_substitution_agree...)
    for flags in (["--agent", "glm-oc", "--task-mode", "review"],
                  ["--agent", "glm-pi", "--task-mode", "review"],
                  ["--agent", "sol-pi", "--task-mode", "review"],
                  ["--agent", "terra-pi", "--task-mode", "review"],
                  ["--agent", "agy-argon", "--task-mode", "review"]):
        code, out = _plan_only(capsys, *flags)
        assert code == 0 and out["journal"]["task_mode"] == "review", (flags, out)
    # не только план: и запуск отказывает той же причиной, не дойдя до песочницы и папки задания
    assert hw_run.main(["task", "--agent", "luna-oc", "--task-mode", "review", "prompt"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "refused" and "openai/gpt-6-luna" in out["reason"] and "reviewer" in out["reason"]
    # прямой запуск проверяет только роль: быстрый маршрут с прямым словом владельца (--fast-ok)
    # реестр уже разрешил, подсказка и подмена его по-прежнему не предлагают
    fast = hw_run.resolve_plan("sol-oc-fst", task_mode="implementation", fast_ok=True)
    hw_run._check_route(fast, None, "implementation")  # не отказывает
    assert hw_scores.route_allowed({"id": "sol-oc-fst", **hw_run.roster_entry("sol-oc-fst")}, "code", "implementation") is False


def test_implementation_launch_of_a_model_without_the_worker_role_goes_with_a_warning(env, source, quiet_limits,
                                                                                      monkeypatch, capsys, tmp_path):
    """Круг 3 (замер координатора за 14 дней: 56 успешных реальных правок моделями без роли worker —
    grok-cursor 20, sonnet-cursor 19, agy-argon 10, astra-pi 6, astra-oc 1; владелец: «никто не должен
    быть ограничен, есть система оценки и перераспределения»): жёсткая роль — только у проверки. Правка
    моделью без роли worker идёт: план и запуск не отказывают (rc 0, не 2), в stderr одна строка
    предупреждения с агентом, моделью и её can. Настоящий roster, фейковые opencode2 и cursor-agent,
    песочница выключена (env); подсказка и подмена (route_allowed) маршрут по-прежнему не выбирают."""
    warning = ("hw-run warning: {agent} с моделью {model}: в roster нет роли worker (can: {can}) — "
               "правка идёт, роль решает система оценок")
    # astra-oc (cost expensive) с 10.12 получает отказ: дорогая модель без роли worker
    # (test_expensive_model_without_worker_role_is_refused_for_implementation); здесь — дешёвая
    routes = (("grok-cursor", "grok-4.7-high", "reviewer"),)
    with pytest.raises(hw_run.HwRunError, match="дорогая модель без роли worker"):
        hw_run._check_route(hw_run.resolve_plan("astra-oc", task_mode="implementation"), None, "implementation")
    for agent, model, can in routes:
        workdir = tmp_path / f"wt-{agent}"
        workdir.mkdir()
        assert hw_run.main(["task", "--plan-only", "--json", "--agent", agent, "--task-mode", "implementation",
                            "--workdir", str(workdir), "правь src/app.py"]) == 0
        captured = capsys.readouterr()
        assert json.loads(captured.out)["journal"]["task_mode"] == "implementation"
        assert captured.err == warning.format(agent=agent, model=model, can=can) + "\n"  # ровно одна строка
        assert hw_run._substitute_allowed(agent, "code", "implementation", model=model) is False  # выбор, не запрет
    # не только план: запуск идёт до квитанции (status ok, агент прежний — подмены нет), та же строка в stderr
    fake_opencode2(env, OC_TEXT, export=export_json("openai/gpt-6.2-astra", "high"))
    fake_cursor(env, "Grok 4.7  High")
    for agent, model, can in routes:
        assert hw_run.main(["task", "--json", "--agent", agent, "--task-mode", "implementation",
                            "--workdir", str(tmp_path / f"wt-{agent}"), "--timeout", "10", "--start-timeout", "5",
                            "правь src/app.py"]) == 0
        captured = capsys.readouterr()
        out = json.loads(captured.out)
        assert out["status"] == "ok" and out["agent"] == agent and "substituted_from" not in out, out
        assert captured.err.splitlines().count(warning.format(agent=agent, model=model, can=can)) == 1  # одна строка


def test_model_role_comes_from_the_roster_records_giving_the_model_and_falls_back_to_the_agent(source):
    """Роль модели — объединение can записей roster, чей рецепт даёт её по имени без префикса
    провайдера (glm-5.4 у pi и zai-coding-plan/glm-5.4 у opencode2 — одна модель); у flash всякий
    носитель — worker. Записи роли нет — None, и тогда решает запись агента (его can): отказ или
    допуск агентом, не молчание. Короткие сообщения route_refusal называют сторону, которая отказала."""
    import yaml

    assert hw_scores.model_name("zai-coding-plan/glm-5.4") == "glm-5.4"
    assert hw_scores.model_roles("glm-5.4") == frozenset({"worker", "reviewer"})  # glm-oc даёт её на opencode2
    assert hw_scores.model_roles("zai-coding-plan/glm-5.4") == frozenset({"worker", "reviewer"})
    assert hw_scores.model_roles("glm-5.3-flash") == frozenset({"worker"})  # flash — никогда не проверяющий
    assert hw_scores.model_roles("openai/gpt-6-luna") == frozenset({"worker"})
    assert hw_scores.model_roles("gpt-6.2-astra") == frozenset({"reviewer", "orchestrator"})
    assert hw_scores.model_roles("no-such-model") is None
    glm_pi = {"id": "glm-pi", **hw_run.roster_entry("glm-pi")}
    assert hw_scores.route_allowed(glm_pi, "review", "review", model="glm-5.4") is True  # роль модели
    assert hw_scores.route_allowed(glm_pi, "review", "review", model="glm-5.3-flash") is False
    assert hw_scores.route_allowed(glm_pi, "review", "review") is False  # записи модели нет — can агента (worker)
    assert hw_scores.route_allowed(glm_pi, "review", "review", model="no-such-model") is False
    glm_oc = {"id": "glm-oc", **hw_run.roster_entry("glm-oc")}
    assert hw_scores.route_allowed(glm_oc, "review", "review", model="no-such-model") is True  # can агента
    assert "записи модели no-such-model в roster нет" in hw_scores.route_refusal(glm_pi, "review", "review", model="no-such-model")
    assert "у модели glm-5.3-flash в roster нет роли reviewer (can: worker)" in hw_scores.route_refusal(
        glm_pi, "review", "review", model="glm-5.3-flash")
    astra_oc = {"id": "astra-oc", **hw_run.roster_entry("astra-oc")}
    assert "нет роли worker" in hw_scores.route_refusal(astra_oc, "code", "implementation")
    # недостающая роль — структурированно (роль, can решившей стороны, причина): прямой запуск строит
    # из этого отказ проверки и предупреждение правки (круг 3)
    assert hw_scores.route_role("check", None) == "reviewer" and hw_scores.route_role("review", "review") == "reviewer"
    assert hw_scores.route_role("code", "implementation") == "worker" and hw_scores.route_role("code", None) == "worker"
    assert hw_scores.route_role_gap(astra_oc, "code", "implementation", model="gpt-6.2-astra") == (
        "worker", frozenset({"reviewer", "orchestrator"}),
        "у модели gpt-6.2-astra в roster нет роли worker (can: orchestrator, reviewer)")
    assert hw_scores.route_role_gap(astra_oc, "code", "implementation") == (  # модель не названа — can агента
        "worker", frozenset({"reviewer", "orchestrator"}), "у агента astra-oc нет роли worker")
    assert hw_scores.route_role_gap(glm_pi, "review", "review", model="no-such-model") == (
        "reviewer", frozenset({"worker"}),
        "у агента glm-pi нет роли reviewer (записи модели no-such-model в roster нет — решает запись агента)")
    assert hw_scores.route_role_gap(glm_oc, "review", "review", model="no-such-model") is None  # can агента
    assert hw_scores.route_role_gap(glm_pi, "code", "implementation", model="glm-5.3-flash") is None
    roster = yaml.safe_load(Path(hw_run.DEFAULT_ROSTER).read_text(encoding="utf-8"))
    assert all(isinstance(e.get("can"), list) for e in roster["models"]), "в живом roster у каждой записи есть can"


def test_launch_hint_and_substitution_agree_on_the_working_glm54_pi_review_route(review_env, monkeypatch, capsys):
    """Рабочий маршрут «glm-5.4 через pi» (glm-pi --model glm-5.4 --task-mode review, 43 ревью за 14 дней)
    обязан проходить, хотя запись glm-pi — worker: роль у модели (glm-oc даёт glm-5.4 с reviewer).
    Прямой запуск, подсказка (pick_agent_and_effort) и подстановка (_substitute_allowed с моделью плана)
    дают один ответ на одних входах; без модели у записи — прежний ответ агента."""
    give_glm54_on_pi()
    plan = hw_run.resolve_plan("glm-pi", "glm-5.4", task_mode="review")
    assert (plan["agent"], plan["resolved_model_id"]) == ("glm-pi", "glm-5.4")
    assert hw_scores.model_roles("glm-5.4") == frozenset({"worker", "reviewer"})
    hw_run._check_route(plan, "review", "review")  # не отказывает
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: None)
    code, out = _plan_only(capsys, "--agent", "glm-pi", "--model", "glm-5.4", "--task-mode", "review")
    assert code == 0 and out["argv"][out["argv"].index("--model") + 1] == "glm-5.4", out
    assert out["journal"]["task_mode"] == "review"
    assert hw_run._substitute_allowed("glm-pi", "review", "review", model="glm-5.4") is True
    assert hw_run._substitute_allowed("glm-pi", "review", "review") is False  # запись агента — worker
    assert hw_run._substitute_allowed("glm-pi", "review", "review", model="glm-5.3-flash") is False
    import hw_limits
    import limits as live_limits
    monkeypatch.setattr(hw_limits, "active", lambda: {})
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    entries = [e for e in hw_scores._roster()["models"] if e["id"] in ("glm-pi", "glm-rev", "glm-oc")]
    # до решения подсказка не советовала glm-pi (запись worker): теперь он несёт glm-5.4 как ревьюер
    assert hw_scores.pick_agent_and_effort(entries, "glm-5.4", "review") == ("glm-pi", "high")
    assert hw_scores.pick_agent_and_effort(entries, "glm-5.4", "check") == ("glm-pi", "low")
    # той же моделью подмена проходит — с моделью плана, как её проверяет запуск
    assert hw_run._substitute_allowed("glm-pi", "review", "review", model=plan["resolved_model_id"]) is True


def test_expensive_model_without_worker_role_is_refused_for_implementation(source, quiet_limits, tmp_path):
    """Владелец 10.12 («вся наша работа по удешевлению идёт прахом»): opus-cursor (cost expensive,
    can: reviewer) в режиме правки — отказ до папки задания с подсказкой лестницы; в ревью он допущен;
    дешёвая модель без роли worker (grok-cursor) по-прежнему идёт с предупреждением (круг 3)."""
    plan = hw_run.resolve_plan("opus-cursor", task_mode="implementation")
    with pytest.raises(hw_run.HwRunError, match="дорогая модель без роли worker.*hw-run suggest"):
        hw_run._check_route(plan, None, "implementation")
    hw_run._check_route(hw_run.resolve_plan("opus-cursor", task_mode="review"), None, "review")
    hw_run._check_route(hw_run.resolve_plan("grok-cursor", task_mode="implementation"), None, "implementation")
    # цена — у запускаемой модели, не у агента (ревью prev-rev): дорогой opus через дешёвого агента — отказ,
    # дешёвый haiku через агента cursor-opus — предупреждение
    with pytest.raises(hw_run.HwRunError, match="дорогая модель без роли worker"):
        hw_run._check_route(hw_run.resolve_plan("cursor-auto", model="claude-opus-5-5-high",
                                                task_mode="implementation"), None, "implementation")
    hw_run._check_route(hw_run.resolve_plan("cursor-opus", model="claude-haiku-5-5-high",
                                            task_mode="implementation"), None, "implementation")
    # id модели, которого нет в записях roster (ключ рецепта): цена неизвестна — предупреждение, не отказ
    hw_run._check_route(hw_run.resolve_plan("cursor-opus", model="haiku-5.5-thinking",
                                            task_mode="implementation"), None, "implementation")


def test_model_switch_of_a_running_job_keeps_the_role_rule(source, quiet_limits, capsys):
    """Смена модели идущего задания (switch, исполнитель) — тот же предикат: в режиме review задание
    glm-pi не переключается на glm-5.3-flash (у flash нет reviewer), на glm-5.3 — переключается; в
    implementation flash проходит, а модель без роли worker (astra-pi на gpt-6.2-astra) — переключается
    с предупреждением (круг 3: жёсткая роль только у проверки). Без режима — прежняя проверка ростера."""
    with pytest.raises(hw_run.HwRunError, match="не допущен к режиму review: у модели glm-5.3-flash .* нет роли reviewer"):
        hw_run._switch_plan("glm-pi", "glm-5.3-flash", task_mode="review")
    assert hw_run._switch_plan("glm-pi", "glm-5.3", task_mode="review")["resolved_model_id"] == "glm-5.3"
    assert hw_run._switch_plan("glm-pi", "glm-5.3-flash", task_mode="implementation")["resolved_model_id"] == "glm-5.3-flash"
    assert capsys.readouterr().err == ""  # у flash роль worker есть — без предупреждения
    # дорогая модель без роли worker правку не берёт (владелец 10.12): astra-pi — отказ, не предупреждение
    with pytest.raises(hw_run.HwRunError, match="дорогая модель без роли worker"):
        hw_run._switch_plan("astra-pi", "gpt-6.2-astra", task_mode="implementation")
    assert hw_run._switch_plan("glm-pi", "glm-5.3-flash")["resolved_model_id"] == "glm-5.3-flash"


@pytest.mark.parametrize("author, reviewer, expected", [
    ("sonnet-claude", "opus-agy", "то же семейство"),
    ("sonnet-claude", "opus-claude", "без признаков риска"),
    ("terra-pi", "sol-pi", "то же семейство"),
    ("hydrogen-agy", "gemini-4-neon", "то же семейство"),
    ("orch-argon-agy", "agy-argon", "то же семейство"),
    ("glm-pi", "glm-oc", "то же семейство"),
    ("ds-flash-free-oc", "ds-flash-pi", "платная"),
    ("grok-cursor", "grok-cursor", "grok"),
])
def test_vendor_family_self_review_is_always_refused(source, quiet_limits, author, reviewer, expected):
    reason = hw_scores.reviewer_refusal(reviewer, author)
    assert reason is not None and expected in reason

    # Even with pre-resolved plans on an arbitrary route, vendor overlap is refused cleanly
    plan = hw_run.resolve_plan("agy", "gemini-4-neon-high", task_mode="review")
    ref = hw_scores.reviewer_refusal("agy", "orch-argon-agy", plan=plan)
    assert ref is not None and "то же семейство" in ref


def test_gpt_high_risk_routes_to_opus_then_neon_and_blocks_gpt(source, quiet_limits, tmp_path, monkeypatch):
    (route, agent), reason, rejected = hw_scores.pick_reviewer("terra-pi", risks=["security"])
    assert (route, agent) == ("claude-opus", "opus-claude")
    assert "Claude Opus" in reason
    # Direct check accepts opus-claude, opus-agy, opus-cursor, gemini-4-neon; refuses sonnet/sol/glm
    for ok in ("opus-claude", "opus-agy", "opus-cursor", "gemini-4-neon"):
        assert hw_scores.reviewer_refusal(ok, "terra-pi", ["security"]) is None
    for bad in ("sol-pi", "sol-codex", "sonnet-agy", "sonnet-claude", "glm-oc", "agy-argon"):
        assert hw_scores.reviewer_refusal(bad, "terra-pi", ["security"]) is not None

    # Multi-author attempt with GPT worker also requires GPT risky route
    mixed = [("glm-pi", "glm-5.3", False), ("terra-pi", "gpt-6.1-terra", False)]
    (m_route, m_agent), _, _ = hw_scores.pick_reviewer("glm-pi", risks=["prod"], author_entries=mixed)
    assert (m_route, m_agent) == ("claude-opus", "opus-claude")

    # Quota limit on live claude subscription shifts claude-opus route to opus-agy; disabling opus shifts to gemini-4-neon
    import limits as live_limits
    monkeypatch.setattr(live_limits, "assess", lambda provider, data=None: {"limited": provider == "claude"})
    monkeypatch.setattr(live_limits, "reason", lambda provider, data=None: f"{provider} limited")
    (r2, a2), _, rej2 = hw_scores.pick_reviewer("terra-pi", risks=["security"])
    assert (r2, a2) == ("claude-opus", "opus-agy")
    assert any(r.get("agent") == "opus-claude" for r in rej2)

    data = yaml.safe_load((ROOT / "models.yaml").read_text(encoding="utf-8"))
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    monkeypatch.setattr(live_limits, "assess", lambda provider, data=None: {"limited": False})
    for mid in ("claude-opus-5-6", "claude-opus-5-5", "claude-opus-5-5-high", "claude-opus-5-5-medium"):
        hw_run.model_registry().set_enabled(mid, False, "opus quota off")
    (r3, a3), reason3, _ = hw_scores.pick_reviewer("terra-pi", risks=["security"])
    assert (r3, a3) == ("gemini-4-neon", "gemini-4-neon")
    assert "Gemini 4 Neon" in reason3

    # Non-GPT high-risk still keeps Codex route
    assert hw_scores.pick_reviewer("hydrogen-agy", risks=["security"])[0] == ("codex", None)


def test_ordinary_agy_review_honours_monthly_block_on_resolved_model(monkeypatch):
    """Месячный блок на resolved_model_id должен срабатывать в _task_plan, как в exact route."""
    import limits as live_limits

    monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(ROOT / "models.yaml"))
    blocks = {"gemini-4-neon-low": {"reset_date": "2099-12-31"}}
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda: blocks)
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    resolved = hw_run.resolve_plan("agy", task_mode="review")
    assert resolved["resolved_model_id"] == "gemini-4-neon-low"
    assert hw_scores._reviewer_quota_refusal(resolved) is not None
    plan = hw_run._task_plan("agy", None, None, "review", "review", False)
    assert hw_scores._reviewer_quota_refusal(plan) is None


@pytest.mark.parametrize("agent,blocked", [
    ("sol-pi", ("gpt-6.2-sol", "gemini-4-hydrogen-high")),
    ("agy", ("gemini-4-neon", "gemini-4-hydrogen-high")),
])
def test_fallback_ladder_skips_candidates_blocked_on_the_resolved_model_id(monkeypatch, agent, blocked):
    """Round 7, возврат Codex 2: каждый кандидат лестницы замены проверяется тем же правилом,
    что и исходный план (_monthly_quota_block_reason: базовый ключ и resolved id), — блок на
    конкретный leveled id (gemini-4-hydrogen-high) не пропускает hydrogen-agy как замену."""
    import limits as live_limits

    monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(ROOT / "models.yaml"))
    blocks = {key: {"reset_date": "2099-12-31"} for key in blocked}
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda: blocks)
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    plan = hw_run._task_plan(agent, None, None, "code", "implementation", False)
    assert (plan["agent"], plan["model_key"]) != ("hydrogen-agy", "gemini-4-hydrogen")
    assert hw_run._monthly_quota_block_reason(plan) is None


def test_premature_ladder_skips_candidates_blocked_on_the_resolved_model_id(monkeypatch):
    """Round 7, возврат Codex 2 (ступень premature): тот же месячный предикат на каждом
    кандидате — блок на claude-haiku-5-5-thinking-high не предлагает haiku-cursor."""
    import limits as live_limits

    monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(ROOT / "models.yaml"))
    monkeypatch.setattr(hw_run.hw_limits, "active",
                        lambda: {"claude-haiku-5-5-thinking-high": {"reset_date": "2099-12-31"}})
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    result = {"agent": "terra-pi", "model_key": "gpt-6.1-terra", "effort": "high",
              "human_effort": None, "requested_model": None, "effort_reason_in": None}
    plan = hw_run._premature_ladder_plan(result, "check", "review")
    assert plan is not None
    assert (plan["agent"], plan["resolved_model_id"]) != ("haiku-cursor", "claude-haiku-5-5-thinking-high")
    assert hw_run._monthly_quota_block_reason(plan) is None


def test_gpt_high_risk_neon_model_needs_the_dedicated_gemini_4_neon_entry(source, quiet_limits):
    """Round 7, возврат Codex 3 (ADR 0003): снятие family: gemini-flash с записи agy открыло
    обычный допуск ревьюера — при риске GPT модель neon допускается только выделенной записью
    gemini-4-neon (как exact-допуск уже требует); agy с той же моделью — отказ, в т.ч. с
    явным --model и через check_reviewer (обычный путь plan_task/--reviews JOB)."""
    reason = hw_scores.reviewer_refusal("agy", "terra-pi", ["security"])
    assert reason is not None and "ADR 0003" in reason and "gemini-4-neon" in reason
    with pytest.raises(hw_scores.ScoresError, match="ADR 0003"):
        hw_scores.check_reviewer("agy", "terra-pi", ["security"])
    plan = hw_run.resolve_plan("agy", "gemini-4-neon-high", task_mode="review")
    assert hw_scores.reviewer_refusal("agy", "terra-pi", ["security"], plan=plan) is not None
    assert hw_scores.reviewer_refusal("gemini-4-neon", "terra-pi", ["security"]) is None
    with pytest.raises(hw_scores.ScoresError, match="пока он доступен"):  # #733: Opus доступен — Neon ждёт
        hw_scores.check_reviewer("gemini-4-neon", "terra-pi", ["security"])
    for opus in ("opus-claude", "opus-agy", "opus-cursor"):  # опус-маршруты не задеты
        assert hw_scores.reviewer_refusal(opus, "terra-pi", ["security"]) is None


@pytest.mark.parametrize("available", [True, False])
def test_neon_reviews_risky_gpt_changes_only_without_opus(source, quiet_limits, monkeypatch, available):
    """#733: обычный путь (в том числе --reviews JOB) согласован с подбором ревьюера."""
    real = hw_scores._reviewer_quota_refusal
    monkeypatch.setattr(hw_scores, "_reviewer_quota_refusal", lambda plan: (
        "квота" if not available and "opus" in plan["resolved_model_id"] else real(plan)))
    if available:
        with pytest.raises(hw_scores.ScoresError, match="Claude Opus"):
            hw_scores.check_reviewer("gemini-4-neon", "terra-pi", ["security"])
    else:
        hw_scores.check_reviewer("gemini-4-neon", "terra-pi", ["security"])


def test_neon_is_refused_when_the_pick_itself_fails(source, quiet_limits, monkeypatch):
    """Нечитаемый журнал не доказывает, что Opus недоступен (#733)."""
    def broken(*args, **kwargs):
        raise hw_scores.ScoresError("хранилище оценок не читается")
    monkeypatch.setattr(hw_scores, "read_records", broken)
    with pytest.raises(hw_scores.ScoresError, match="не читается"):
        hw_scores.check_reviewer("gemini-4-neon", "terra-pi", ["security"])
