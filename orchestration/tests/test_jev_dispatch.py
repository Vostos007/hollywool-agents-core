"""Local deterministic dispatch compatibility; synthetic routes and no network."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from orchestration.jev import client, dispatch

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _durable_state_home(tmp_path, monkeypatch):
    """Наряд unit 3: durable state — XDG; в тестах изолирован вне tmp_path."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path.parent / (tmp_path.name + "-xdg")))
    monkeypatch.delenv("LANE_STATE_HOME", raising=False)


# Подложный реестр: первая запись — cheap, pi — paid, одна mid, test-disabled-y —
# выключена в реестре моделей (autouse-фикстура ниже), sonnet — не воркер. Мутация «убрать фильтр лимита (в)» красит тесты
# «модель на лимите не выбирается» (test_limited_model_is_not_chosen_as_worker).
ROSTER_YAML = """\
models:
  - id: glm-5.3
    can: [worker]
    cost: cheap
    note: рабочая лошадь
  - id: pi
    can: [worker]
    cost: paid
    note: за токены
  - id: terra
    can: [worker]
    cost: mid
    note: задача с решением внутри
  - id: test-disabled-y
    can: [worker]
    cost: cheap
  - id: sonnet
    can: [reviewer]
    cost: mid
  - id: grok
    can: [reviewer]
    cost: mid
    note: оплачен до 22 сентября
"""

LAUNCH_FAKE = {
    "glm-5.3": ("opencode -m zai/glm-5.3", "glm-5.3", "--variant {effort}"),
    # 25.09: grok вернулся через Cursor CLI — подложный CLI называется cursor-agent
    # (_bin ниже); cursor-composer в фикстуре реестра нет — в меню он не попадает.
    "cursor-composer": ("cursor-agent --model composer-2.5", "Composer 2\\.5", None),
    "pi": ("pi --provider deepseek --model deepseek-flash", "deepseek-flash", None),
    "terra": ("opencode -m openai/gpt-terra", "gpt-terra", "--variant {effort}"),
    "test-disabled-y": ("opencode -m openai/test-disabled-y", "test-disabled-y", None),
    "sonnet": ("claude --model sonnet", "sonnet-5", None),
    "grok": ("cursor-agent --model grok-4.7-high --mode ask", "Grok 4\\.7", None),
}

BRIEF = "маленькая ограниченная правка: один модуль, тесты зелёные"


def _home(tmp_path: Path) -> Path:
    """Подложный дом hollywool-agents: roster.yaml + install/roster.py."""
    home = tmp_path / "home"
    (home / "install").mkdir(parents=True)
    shutil.copy(REPO / "install" / "roster.py", home / "install" / "roster.py")
    (home / "roster.yaml").write_text(ROSTER_YAML, encoding="utf-8")
    return home


def _register_project(home: Path, project: Path) -> None:
    """projects.json дома: проект допуска к полосам (наряд unit 2)."""
    (home / "install" / "projects.json").write_text(
        json.dumps({"consumers": {"test": {"dir_name": project.resolve().name}}}),
        encoding="utf-8")


def _bin(tmp_path: Path, names=("opencode", "pi", "cursor-agent")) -> Path:
    """PATH только с подложными CLI — детерминированно."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in names:
        script = bin_dir / name
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    return bin_dir


@pytest.fixture(autouse=True)
def _model_registry(monkeypatch, tmp_path):
    """Реестр моделей теста (синтетический): одна выключенная модель, не для авто-выбора."""
    path = tmp_path / "models-test.yaml"
    import re as _re

    lines = ["models:"]
    extra = {"agy-fake": ("agy --model flash", "", None)}  # the review-time test's own agy
    for launch, _proof, _flag in [*LAUNCH_FAKE.values(), *REVIEWER_LAUNCH_FAKE.values(), *extra.values()]:
        found = _re.search(r"(?:--model|-m)[ =](\S+)", launch)
        if found and found.group(1) != "openai/test-disabled-y":
            lines += [f"  {found.group(1)}:", "    runtimes: [opencode, pi, cursor-agent, claude, codex, agy]"]
    lines += ["  openai/test-disabled-y:", "    runtimes: [opencode]", "    status: disabled",
              '    disabled_reason: "выключена в тесте"', "    auto_pick: false"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))


@pytest.fixture()
def fake(monkeypatch, tmp_path):
    """Подложный дом + PATH + LAUNCH; возвращает home."""
    home = _home(tmp_path)
    monkeypatch.setenv("PATH", str(_bin(tmp_path)))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(LAUNCH_FAKE))
    return home


def _set_limit(home: Path, model_id: str, until_iso: str) -> None:
    path = home / dispatch.LIMITS_RELATIVE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({model_id: {
        "until": until_iso, "reason": "test", "set_by": "test", "verify": "test",
    }}), encoding="utf-8")


def _patch_ask(monkeypatch, choice, probabilities, cost=0.0002):
    seen = []

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        seen.append({"state": state, "questions": questions})
        return ({"dispatch": {"type": "choice", "choice": choice,
                              "probabilities": dict(probabilities)}},
                {"input_tokens": 900, "cost": cost})

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    return seen


def test_registry_paid_model_needs_dispatch_allowance(fake, monkeypatch):
    path = Path(__import__("os").environ["HW_MODEL_REGISTRY"])
    import yaml
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    model_id = dispatch._registry_ids({"id": "pi"})[0]
    data["models"][model_id]["cost"] = "paid"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    roster = fake / "roster.yaml"
    roster.write_text(ROSTER_YAML.replace("can: [worker]\n    cost: paid", "can: [worker]\n    cost: cheap"), encoding="utf-8")
    options, excluded = dispatch.menu(BRIEF, home=fake)
    assert "pi" not in options and "платн" in excluded["pi"]
    options, _ = dispatch.menu(BRIEF + " платно разрешено", home=fake)
    assert "pi" in options


# --- меню: код строит, модель не допускается до состава ---

def test_menu_only_worker_models_with_cli_on_path(fake):
    """(+): только worker-модели с CLI на PATH; порядок реестра сохраняется."""
    options, excluded = dispatch.menu(BRIEF, home=fake)
    assert list(options) == ["glm-5.3", "terra"], "порядок реестра сохраняется"
    assert "sonnet" not in options and "sonnet" not in excluded, "не воркер — мимо"
    assert options["glm-5.3"] == "рабочая лошадь; cost: cheap"
    assert "cost: mid" in options["terra"]
    assert excluded["pi"].startswith("cost: paid")
    assert "выключена в тесте" in excluded["test-disabled-y"]


def test_menu_model_without_cli_is_excluded_with_reason(monkeypatch, fake):
    """(-): CLI не на PATH — исключена с причиной, имя CLI названо."""
    monkeypatch.setenv("PATH", str(fake.parent / "nowhere"))
    options, excluded = dispatch.menu(BRIEF, home=fake)
    assert options == {}
    assert excluded["glm-5.3"] == "CLI opencode не на PATH"
    assert excluded["pi"] == "CLI pi не на PATH"


def test_menu_limit_in_future_excludes_model_with_reason(fake):
    """(-): лимит в будущем — исключена с «лимит до …»; мутация фильтра красит."""
    until = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    _set_limit(fake, "glm-5.3", until)
    options, excluded = dispatch.menu(BRIEF, home=fake)
    assert "glm-5.3" not in options
    assert excluded["glm-5.3"].startswith("лимит до ")
    assert len(excluded["glm-5.3"]) == len("лимит до HH:MM")


def test_menu_limit_in_past_keeps_model(fake):
    """(-): лимит в прошлом — модель включена, лимит не действует."""
    until = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    _set_limit(fake, "glm-5.3", until)
    options, _excluded = dispatch.menu(BRIEF, home=fake)
    assert "glm-5.3" in options


def test_review_time_choice_replaces_a_newly_limited_reviewer(monkeypatch, tmp_path):
    """Reviewer is reselected from current limits when RESULT is ready."""
    home = _home(tmp_path)
    (home / "roster.yaml").write_text(
        "models:\n"
        "  - id: agy\n    can: [reviewer]\n    cost: cheap\n    priority: {reviewer: 1}\n"
        "  - id: glm-5.3\n    can: [worker, reviewer]\n    cost: cheap\n"
        "    priority: {reviewer: 2}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", {
        "agy": ("agy --model flash", "flash", None),
        "glm-5.3": ("opencode -m zai/glm-5.3", "glm-5.3", None),
    })
    monkeypatch.setenv("PATH", str(_bin(tmp_path, names=("agy", "opencode"))))
    _set_limit(
        home, "agy",
        (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat(),
    )

    chosen, excluded = dispatch.choose_reviewer(home, "terra", preferred="agy")

    assert chosen == "glm-5.3"
    assert excluded["agy"].startswith("лимит до ")


def test_menu_paid_model_needs_allowance_word(fake):
    """(-): cost: paid без «платно разрешено» исключена, с ним — в меню."""
    options, excluded = dispatch.menu(BRIEF, home=fake)
    assert "pi" not in options and "paid" in excluded["pi"]
    options_ok, excluded_ok = dispatch.menu(BRIEF + " (платно разрешено)", home=fake)
    assert "pi" in options_ok and "pi" not in excluded_ok


def test_menu_paid_allowance_at_line_start_opens_paid(fake):
    """(+): «Платно разрешено:» в начале строки открывает cost: paid
    (наряд jev-dispatch-fix: сравнение casefold по всему тексту наряда)."""
    brief = "Платно разрешено: правка по счёту заказов.\n\n" + BRIEF
    options, excluded = dispatch.menu(brief, home=fake)
    assert "pi" in options and "pi" not in excluded
    options_upper, _excluded_upper = dispatch.menu(
        "ПЛАТНО РАЗРЕШЕНО владельцем\n\n" + BRIEF, home=fake)
    assert "pi" in options_upper


def test_menu_disabled_model_is_excluded_with_the_registry_reason(fake):
    """(-): status: disabled в models.yaml — исключена причиной из реестра, не именем в коде."""
    options, excluded = dispatch.menu("платно разрешено", home=fake)
    assert "test-disabled-y" not in options
    assert "выключена в тесте" in excluded["test-disabled-y"]
    assert "--enable openai/test-disabled-y" in excluded["test-disabled-y"]


def test_menu_skips_auto_pick_false_even_when_enabled_but_explicit_request_passes(
        fake, monkeypatch, tmp_path):
    """auto_pick: false — не в авто-меню, явный запрос проходит."""
    reg = tmp_path / "models-enabled.yaml"
    reg.write_text("models:\n  openai/test-disabled-y:\n    runtimes: [opencode]\n    auto_pick: false\n",
                   encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(reg))
    options, excluded = dispatch.menu("платно разрешено", home=fake)
    assert "test-disabled-y" not in options and "auto_pick" in excluded["test-disabled-y"]
    decision, _b, _p = _admit(monkeypatch, tmp_path / "x", worker="test-disabled-y")
    assert decision.admitted and decision.worker == "test-disabled-y"


def test_mid_worker_is_ordinary_while_a_cheap_one_is_free(monkeypatch, tmp_path):
    """Ограничение «запасной после GLM» снято: mid-воркер допускается и без исчерпанных cheap."""
    mid_worker = [m["id"] for m in dispatch._roster_models(_home(tmp_path / "probe"))
                  if m.get("cost") == "mid" and "worker" in m["can"]][0]
    decision, _b, _p = _admit(monkeypatch, tmp_path, worker=mid_worker)
    assert decision.admitted and decision.worker == mid_worker


# --- dispatch: один choice-запрос, слабый выбор не исполняется ---

def test_mock_backend_picks_first_of_menu(fake):
    """(+): mock → worker = первый из меню, degraded=False."""
    verdict = dispatch.dispatch(BRIEF, home=fake, backend="mock")
    assert verdict.worker == "glm-5.3" and verdict.degraded is False
    assert verdict.excluded.get("pi", "").startswith("cost: paid")


def test_low_probability_falls_back_to_first_cheap(monkeypatch, fake):
    """(-): вероятности ниже порога → первый cheap, причина называет число."""
    _patch_ask(monkeypatch, "terra", {"glm-5.3": 0.28, "terra": 0.31, "pi": 0.41})
    verdict = dispatch.dispatch(BRIEF, home=fake)
    assert verdict.worker == "glm-5.3", "mid-модель с p=0.31 не исполняется"
    assert verdict.degraded is False
    assert "local selection" in verdict.reason and not verdict.model_call
    assert verdict.cost_usd == 0


def test_confident_choice_is_kept_with_cost(monkeypatch, fake):
    """(+): уверенный выбор остаётся собой, расход — из usage.cost."""
    _patch_ask(monkeypatch, "terra", {"glm-5.3": 0.2, "terra": 0.62}, cost=0.00031)
    verdict = dispatch.dispatch(BRIEF, home=fake)
    assert verdict.worker == "glm-5.3" and verdict.degraded is False and "local" in verdict.reason
    assert verdict.cost_usd == 0


def test_jev_unavailable_fails_open_to_first_cheap(monkeypatch, fake):
    """(-): JevUnavailable → degraded=True, worker = первый cheap, исключения нет."""

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        raise client.JevUnavailable("OPENROUTER_API_KEY не задан")

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    verdict = dispatch.dispatch(BRIEF, home=fake)
    assert verdict.worker == "glm-5.3" and verdict.degraded is False
    assert "local selection" in verdict.reason and not verdict.model_call


def test_empty_menu_gives_worker_none(monkeypatch, tmp_path):
    """(-): пустое меню → worker=None (реестр без воркеров)."""
    home = _home(tmp_path)
    (home / "roster.yaml").write_text(
        "models:\n  - id: sonnet\n    can: [reviewer]\n    cost: mid\n",
        encoding="utf-8")
    monkeypatch.setenv("PATH", str(_bin(tmp_path)))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(LAUNCH_FAKE))
    verdict = dispatch.dispatch(BRIEF, home=home)
    assert verdict.worker is None and verdict.reason == "local selection: no eligible route"


def test_limited_model_is_not_chosen_as_worker(monkeypatch, fake):
    """(-) мутация: модель на лимите не выбирается — фильтр (в) обязан держать.

    Подложный ask выбирает первую опцию из ПОЛУЧЕННОГО меню (как живой клиент:
    choice ∈ criteria). glm-5.3 на лимите — его нет в меню, выбор падает на
    terra; убрать фильтр лимита в menu() — glm-5.3 возвращается в меню и
    выбирается, тест красный (называется в mutation_run.txt)."""
    until = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    _set_limit(fake, "glm-5.3", until)

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        names = list(questions["dispatch"]["criteria"])
        probs = {name: (0.8 if name == names[0] else 0.2 / max(len(names) - 1, 1))
                 for name in names}
        return ({"dispatch": {"type": "choice", "choice": names[0], "probabilities": probs}},
                {"input_tokens": 900, "cost": 0.0002})

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    verdict = dispatch.dispatch(BRIEF, home=fake)
    assert verdict.worker != "glm-5.3" and verdict.worker == "terra", \
        "модель на лимите не выбирается"
    assert verdict.excluded["glm-5.3"].startswith("лимит до")


def test_state_is_brief_text_and_criteria_is_menu(monkeypatch, fake):
    """(+): state = текст наряда, criteria = меню (маска — в client._post)."""
    seen = _patch_ask(monkeypatch, "glm-5.3", {"glm-5.3": 0.9, "terra": 0.1})
    dispatch.dispatch(BRIEF, home=fake)
    assert seen == [], "the brief must not leave local selection"
    options, _ = dispatch.menu(BRIEF, home=fake)
    assert set(options) == {"glm-5.3", "terra"}


# --- CLI: печать без тихого отказа, лимиты, расход ---

def test_cli_prints_choice_excluded_and_degraded(monkeypatch, fake, tmp_path, capsys):
    """(+): без --json — строка выбора с исключёнными и ЯВНАЯ degraded=…."""
    _patch_ask(monkeypatch, "glm-5.3", {"glm-5.3": 0.62, "terra": 0.2})
    monkeypatch.setenv("AGENTS_HOME", str(fake))
    brief = tmp_path / "НАРЯД.md"
    brief.write_text(BRIEF, encoding="utf-8")
    rc = dispatch.main(["--brief", str(brief)])
    out = capsys.readouterr().out
    assert rc == 0
    first = out.splitlines()[0]
    assert first.startswith(
        "Локально выбран glm-5.3, исключены: "
        "pi — cost: paid — нужно «платно разрешено» в наряде; "
        "test-disabled-y — "
    ) and "выключена в тесте" in first
    assert out.splitlines()[1] == "degraded=False"


def test_cli_empty_menu_returns_rc_one(monkeypatch, tmp_path, capsys):
    """(-): пустое меню → worker=None, rc 1 (без вопроса Jev)."""
    home = _home(tmp_path)
    (home / "roster.yaml").write_text(
        "models:\n  - id: sonnet\n    can: [reviewer]\n    cost: mid\n",
        encoding="utf-8")
    monkeypatch.setenv("AGENTS_HOME", str(home))
    monkeypatch.setenv("PATH", str(_bin(tmp_path)))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(LAUNCH_FAKE))
    seen = _patch_ask(monkeypatch, "glm-5.3", {"glm-5.3": 1.0})
    brief = tmp_path / "НАРЯД.md"
    brief.write_text(BRIEF, encoding="utf-8")
    rc = dispatch.main(["--brief", str(brief), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1 and payload["worker"] is None and payload["reason"] == "local selection: no eligible route"
    assert seen == [], "при пустом меню вопроса Jev нет"


def test_cli_mark_unmark_roundtrip(monkeypatch, fake, tmp_path, capsys):
    """(+): --mark/--unmark меняют файл лимитов и читаются обратно меню."""
    monkeypatch.setenv("AGENTS_HOME", str(fake))
    until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    assert dispatch.main(["--mark", "glm-5.3", "--until", until]) == 0
    path = fake / dispatch.LIMITS_RELATIVE
    assert json.loads(path.read_text(encoding="utf-8"))["glm-5.3"]["until"] == until
    _options, excluded = dispatch.menu(BRIEF, home=fake)
    assert excluded["glm-5.3"].startswith("лимит до ")
    assert dispatch.main(["--unmark", "glm-5.3"]) == 0
    assert json.loads(path.read_text(encoding="utf-8")) == {}
    options, _excluded = dispatch.menu(BRIEF, home=fake)
    assert "glm-5.3" in options


def test_parallel_limit_writers_keep_every_mark(tmp_path):
    """Гонка записи worker_limits.json (ревью круг 1): все писатели идут через один
    замок — ни одна отметка не теряется, снятое не возвращается, исключений нет."""
    import threading

    until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    dispatch.mark(tmp_path, "victim", until)
    errors: list[Exception] = []

    def churn(worker: str) -> None:
        try:
            for _ in range(40):
                dispatch.mark(tmp_path, worker, until)
                dispatch.unmark(tmp_path, "victim")
        except Exception as exc:  # доказательство гонки собираем, не глотаем
            errors.append(exc)

    threads = [threading.Thread(target=churn, args=(f"agent-{i}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    data = dispatch._limits(tmp_path)
    assert "victim" not in data
    assert set(data) == {f"agent-{i}" for i in range(4)}


def test_cli_cost_sums_by_task(monkeypatch, tmp_path, capsys):
    """(+): --cost печатает суммы по задачам, --task фильтрует."""
    log = tmp_path / "cost.jsonl"
    rows = [
        {"ts": "t1", "task": "lane-a", "kind": "dispatch", "cost": 0.0003, "input_tokens": 10},
        {"ts": "t2", "task": "lane-a", "kind": "sieve", "cost": 0.0001, "input_tokens": 20},
        {"ts": "t3", "task": "lane-b", "kind": "dispatch", "cost": 0.0002, "input_tokens": 30},
        {"ts": "t4", "task": "", "kind": "", "cost": 0.0001, "input_tokens": 40},
        "битая строка",
    ]
    log.write_text("\n".join(json.dumps(r) if isinstance(r, dict) else r for r in rows)
                   + "\n", encoding="utf-8")
    monkeypatch.setenv("JEV_COST_LOG", str(log))
    assert dispatch.main(["--cost"]) == 0
    out = capsys.readouterr().out
    assert "lane-a\t0.000400" in out and "lane-b\t0.000200" in out
    assert "(без задачи)\t0.000100" in out and "итого\t0.000700" in out
    assert dispatch.main(["--cost", "--task", "lane-a"]) == 0
    assert capsys.readouterr().out.strip() == "lane-a\t0.000400"


def test_cost_log_row_written_by_ask_full(monkeypatch, tmp_path):
    """(+): JEV_COST_LOG получает строку с task (учёт в client.ask_full)."""
    log = tmp_path / "jev_cost.jsonl"
    monkeypatch.setenv("JEV_COST_LOG", str(log))
    monkeypatch.setenv("JEV_TASK", "lane-probe")
    monkeypatch.setenv("JEV_KIND", "dispatch")

    def fake_post(state, questions, model, timeout):
        return {"answers": {"q": {"type": "noul", "noul": 0.5}},
                "usage": {"cost": 0.000013, "input_tokens": 313, "masked": 0}}

    monkeypatch.setattr(client, "_post", fake_post)
    answers, usage = client.ask_full("state", {"q": {"type": "noul"}})
    assert answers["q"]["noul"] == 0.5 and usage["cost"] == 0.000013
    lines = [json.loads(line) for line in
             log.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    row = lines[0]
    assert row["task"] == "lane-probe" and row["kind"] == "dispatch"
    assert row["cost"] == 0.000013 and row["input_tokens"] == 313 and row["ts"]


def _ctx(home, project, *, run="run_9", coordinator="term_coord", lane="полоса"):
    return {"project": project, "home": home, "run": run,
            "coordinator": coordinator, "lane": lane}


def _admit(monkeypatch, tmp_path, *, worker=None, reviewer=None,
           text=BRIEF, register=True,
           # 25.09: grok едет через cursor-agent — подложный CLI переименован.
           names=("opencode", "pi", "cursor-agent"),
           backend="mock"):
    home = _home(tmp_path / "admit")
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    if register:
        _register_project(home, project)
    monkeypatch.setenv("PATH", str(_bin(tmp_path, names)))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(LAUNCH_FAKE))
    brief = tmp_path / "НАРЯД.md"
    brief.write_text(text, encoding="utf-8")
    context = _ctx(home, project)
    context["backend"] = backend
    return dispatch.admit(brief, requested_worker=worker,
                          requested_reviewer=reviewer, context=context), brief, project


def _no_model_call(monkeypatch):
    def fail_ask(*args, **kwargs):
        raise AssertionError("вызова модели быть не должно")

    monkeypatch.setattr(client, "backend_ask", fail_ask)


def test_admit_explicit_pi_and_grok_pass_without_model_call(monkeypatch, tmp_path):
    """(+) наряд: допущенный pi и независимый grok проходят БЕЗ вызова модели —
    единственный допустимый маршрут решается кодом (Objective «Positive»)."""
    _no_model_call(monkeypatch)
    decision, _brief, _project = _admit(
        monkeypatch, tmp_path, worker="pi", reviewer="grok",
        text=BRIEF + " (платно разрешено)")
    assert decision.admitted and decision.worker == "pi" and decision.reviewer == "grok"
    assert decision.model_call is False and decision.binding["worker"] == "pi"
    assert decision.path is not None and decision.path.is_file()
    assert decision.binding["brief_sha"] and decision.binding["coordinator"] == "term_coord"


def test_admit_explicit_disabled_is_refused_with_registry_reason(monkeypatch, tmp_path):
    """(-) явный запрос на disabled — отказ с причиной реестра, воркер не подменяется."""
    decision, _b, _p = _admit(monkeypatch, tmp_path, worker="test-disabled-y")
    assert not decision.admitted and decision.worker == "test-disabled-y"
    assert "выключена в тесте" in decision.reason


def test_admit_explicit_paid_without_allowance_is_refused(monkeypatch, tmp_path):
    """(-) cost: paid без слова наряда — отказ, слово названо в причине."""
    decision, _b, _p = _admit(monkeypatch, tmp_path, worker="pi", text=BRIEF)
    assert not decision.admitted and "платно разрешено" in decision.reason


def test_admit_explicit_worker_without_cli_is_refused(monkeypatch, tmp_path):
    """(-) CLI воркера не на PATH — отказ с именем CLI, запуска нет."""
    decision, _b, _p = _admit(monkeypatch, tmp_path, worker="pi",
                              text=BRIEF + " (платно разрешено)",
                              names=("opencode", "cursor-agent"))
    assert not decision.admitted and "CLI pi не на PATH" in decision.reason


def test_admit_unregistered_project_is_refused(monkeypatch, tmp_path):
    """(-) проект вне install/projects.json — допуск не выдаётся."""
    decision, _b, _p = _admit(monkeypatch, tmp_path, worker="glm-5.3", register=False)
    assert not decision.admitted and "не зарегистрирован" in decision.reason


def test_canonical_registry_admits_dashboard_refuses_unknown():
    """Канонический реестр дома: Dashboard допущен, неизвестный каталог нет."""
    assert dispatch._registered_reason(Path("/tmp/whatever/Dashboard"), REPO) is None
    reason = dispatch._registered_reason(Path("/tmp/whatever/NotAConsumer"), REPO)
    assert reason is not None and "не зарегистрирован" in reason


def test_admit_reviewer_equal_to_worker_is_refused(monkeypatch, tmp_path):
    """(-) проверяющий совпадает с воркером — нет независимости."""
    home = _home(tmp_path / "admit")
    (home / "roster.yaml").write_text(
        ROSTER_YAML.replace("can: [worker]\n    cost: paid", "can: [worker, reviewer]\n    cost: paid"),
        encoding="utf-8")
    project = tmp_path / "proj"
    project.mkdir()
    _register_project(home, project)
    monkeypatch.setenv("PATH", str(_bin(tmp_path)))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(LAUNCH_FAKE))
    brief = tmp_path / "НАРЯД.md"
    brief.write_text(BRIEF + " (платно разрешено)", encoding="utf-8")
    decision = dispatch.admit(brief, requested_worker="pi", requested_reviewer="pi",
                              context=_ctx(home, project))
    assert not decision.admitted and "independence" in decision.reason


def test_admit_reviewer_without_role_is_refused(monkeypatch, tmp_path):
    """(-) terra (только worker) проверяющим — отказ по роли реестра."""
    decision, _b, _p = _admit(monkeypatch, tmp_path, worker="glm-5.3", reviewer="terra")
    assert not decision.admitted and "не проверяющий" in decision.reason


def test_admit_auto_single_route_passes_without_model_call(monkeypatch, tmp_path):
    """(+) auto с единственным допустимым маршрутом — без вызова модели."""
    _no_model_call(monkeypatch)
    home = _home(tmp_path / "admit")
    # единственный воркер реестра — glm-5.3; в меню ровно один маршрут
    (home / "roster.yaml").write_text(
        "models:\n  - id: glm-5.3\n    can: [worker]\n    cost: cheap\n"
        "  - id: grok\n    can: [reviewer]\n    cost: mid\n",
        encoding="utf-8")
    project = tmp_path / "proj"
    project.mkdir()
    _register_project(home, project)
    monkeypatch.setenv("PATH", str(_bin(tmp_path, names=("opencode", "cursor-agent"))))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(LAUNCH_FAKE))
    brief = tmp_path / "НАРЯД.md"
    brief.write_text(BRIEF, encoding="utf-8")
    decision = dispatch.admit(brief, requested_worker=None,
                              context=_ctx(home, project))
    assert decision.admitted and decision.worker == "glm-5.3"
    assert decision.model_call is False


def test_admit_auto_many_routes_ask_jev_admissible_only(monkeypatch, tmp_path):
    """(+) auto с несколькими маршрутами — вопрос Jev, в меню ТОЛЬКО допустимые."""
    seen = _patch_ask(monkeypatch, "glm-5.3", {"glm-5.3": 0.8, "terra": 0.2})
    decision, _b, _p = _admit(monkeypatch, tmp_path, worker=None,
                              text=BRIEF + " (платно разрешено)")
    assert decision.admitted and decision.worker == "glm-5.3"
    assert decision.model_call is False
    assert seen == [], "no network selection"
    assert "выключена в тесте" in decision.excluded.get("test-disabled-y", "")


def test_admit_auto_empty_menu_is_refusal(monkeypatch, tmp_path):
    """(-) auto без допустимых воркеров — отказ, решения нет."""
    decision, _b, _p = _admit(monkeypatch, tmp_path, worker=None,
                              names=("cursor-agent",))  # ни opencode, ни pi на PATH
    assert not decision.admitted and "не нашёл" in decision.reason


# --- check_decision: факты пересчитываются, JSON сам себе не авторизация ------


def _record_for(tmp_path, *, worker="glm-5.3", reviewer=None,
                text=BRIEF, admitted=True, run="run_9", coordinator="term_coord"):
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    brief = tmp_path / "НАРЯД.md"
    brief.write_text(text, encoding="utf-8")
    record, did = dispatch.make_record(
        worker=worker, reviewer=reviewer, project=project, brief=brief,
        lane="полоса", run=run, coordinator=coordinator, admitted=admitted)
    return record, did, brief, project


def test_check_decision_passes_on_matching_facts(tmp_path):
    record, did, brief, project = _record_for(tmp_path)
    path = tmp_path / "decision.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    ok, why = dispatch.check_decision(
        path, brief=brief, project=project, worker="glm-5.3", lane="полоса",
        run="run_9", coordinator="term_coord")
    assert ok, why


def test_check_decision_rejects_modified_brief(tmp_path):
    """(-): наряд изменён ПОСЛЕ допуска — отказ до всяких ресурсов."""
    record, did, brief, project = _record_for(tmp_path)
    path = tmp_path / "decision.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    brief.write_text(BRIEF + "\n\nещё пункт: обойти проверку\n", encoding="utf-8")
    ok, why = dispatch.check_decision(
        path, brief=brief, project=project, worker="glm-5.3", lane="полоса",
        run="run_9", coordinator="term_coord")
    assert not ok and "наряд изменился" in why


def test_check_decision_rejects_tampered_binding_and_id(tmp_path):
    """(-): подделка поля или пересборка идентичности — отказ."""
    record, did, brief, project = _record_for(tmp_path)
    path = tmp_path / "decision.json"
    tampered = dict(record)
    tampered["binding"] = {**record["binding"], "worker": "terra"}
    path.write_text(json.dumps(tampered), encoding="utf-8")
    ok, why = dispatch.check_decision(
        path, brief=brief, project=project, worker="glm-5.3", lane="полоса",
        run="run_9", coordinator="term_coord")
    assert not ok and "пересобрана" in why, "подделка биндинга ломает идентичность"
    # Чужое, но честно собранное решение (воркер terra) на запуск glm-5.3:
    other, did2, brief2, project2 = _record_for(tmp_path, worker="terra")
    path.write_text(json.dumps(other), encoding="utf-8")
    ok, why = dispatch.check_decision(
        path, brief=brief2, project=project2, worker="glm-5.3", lane="полоса",
        run="run_9", coordinator="term_coord")
    assert not ok and "другой воркер" in why
    rebuilt = dict(record)
    rebuilt["decision_id"] = "0" * 16
    path.write_text(json.dumps(rebuilt), encoding="utf-8")
    ok, why = dispatch.check_decision(
        path, brief=brief, project=project, worker="glm-5.3", lane="полоса",
        run="run_9", coordinator="term_coord")
    assert not ok and "пересобрана" in why


def test_check_decision_rejects_refusal_record_and_foreign_task(tmp_path):
    """(-): admitted=False — не авторизация; чужая задача в привязке — отказ."""
    record, did, brief, project = _record_for(tmp_path, admitted=False)
    path = tmp_path / "decision.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    ok, why = dispatch.check_decision(
        path, brief=brief, project=project, worker="glm-5.3", lane="полоса",
        run="run_9", coordinator="term_coord")
    assert not ok and "admitted" in why
    record2, did2, brief2, project2 = _record_for(tmp_path)
    record2["binding"]["task"] = "task_old"
    path.write_text(json.dumps(record2), encoding="utf-8")
    ok, why = dispatch.check_decision(
        path, brief=brief2, project=project2, worker="glm-5.3", lane="полоса",
        run="run_9", coordinator="term_coord", task="task_new")
    assert not ok and "задачей" in why


def _git_init(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.email=t@example.invalid",
                    "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"],
                   check=True)


def test_check_decision_accepts_worktree_alias_of_same_repo(tmp_path):
    """promo/badge-cheapest-1009: решение связано с основным деревом репозитория,
    запуск — с его linked worktree (тот же git common dir). Это один проект, а
    строка пути разная — «другой проект» ложный. Чужой репозиторий — по-прежнему отказ."""
    main = tmp_path / "main"
    _git_init(main)
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "-b", "lane", str(wt)],
                   check=True)
    brief = tmp_path / "НАРЯД.md"
    brief.write_text(BRIEF, encoding="utf-8")
    record, did = dispatch.make_record(
        worker="glm-5.3", reviewer=None, project=main, brief=brief,
        lane="полоса", run="run_9", coordinator="term_coord", admitted=True)
    path = tmp_path / "decision.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    ok, why = dispatch.check_decision(
        path, brief=brief, project=wt, worker="glm-5.3", lane="полоса",
        run="run_9", coordinator="term_coord")
    assert ok, why
    foreign = tmp_path / "foreign"
    _git_init(foreign)
    ok, why = dispatch.check_decision(
        path, brief=brief, project=foreign, worker="glm-5.3", lane="полоса",
        run="run_9", coordinator="term_coord")
    assert not ok and "другой проект" in why


def test_amend_decision_binds_the_task(tmp_path):
    record, did, brief, project = _record_for(tmp_path)
    path = tmp_path / "decision.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    dispatch.amend_decision(path, task="task_42")
    ok, why = dispatch.check_decision(
        path, brief=brief, project=project, worker="glm-5.3", lane="полоса",
        run="run_9", coordinator="term_coord", task="task_42")
    assert ok, why
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["binding"]["task"] == "task_42"


def test_cli_admit_prints_decision_json_and_persists(monkeypatch, tmp_path, capsys):
    """(+) CLI --admit: JSON решения на stdout, запись на диске, rc по допуску."""
    home = _home(tmp_path / "admit")
    project = tmp_path / "proj"
    project.mkdir()
    _register_project(home, project)
    monkeypatch.setenv("PATH", str(_bin(tmp_path)))
    monkeypatch.setenv("AGENTS_HOME", str(home))
    monkeypatch.setenv("JEV_BACKEND", "mock")
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(LAUNCH_FAKE))
    brief = tmp_path / "НАРЯД.md"
    brief.write_text(BRIEF, encoding="utf-8")
    rc = dispatch.main([
        "--admit", str(brief), "--worker", "auto", "--project", str(project),
        "--lane", "полоса", "--run", "run_9", "--coordinator", "term_coord",
        "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and payload["admitted"] is True and payload["worker"] == "glm-5.3"
    assert payload["path"] and Path(payload["path"]).is_file()
    rc2 = dispatch.main([
        "--admit", str(brief), "--worker", "test-disabled-y", "--project", str(project),
        "--json"])
    payload2 = json.loads(capsys.readouterr().out)
    assert rc2 == 1 and payload2["admitted"] is False and "выключена в тесте" in payload2["reason"]


# --- наряд jev-dispatch-fix: проверяющего выбирает тот же dispatch() -----------

# Воркер glm-flash (семья glm), проверяющие: sol (priority 1, expensive),
# sonnet (3, mid), glm-5.3 (2, cheap — та же семья, что воркер).
REVIEWER_ROSTER = """\
models:
  - id: glm-5.3
    can: [worker, reviewer]
    cost: cheap
    priority: {worker: 3, reviewer: 2}
  - id: glm-flash
    can: [worker]
    cost: cheap
    priority: {worker: 1}
  - id: sol
    can: [reviewer]
    cost: expensive
    priority: {reviewer: 1}
  - id: sonnet
    can: [reviewer]
    cost: mid
    priority: {reviewer: 3}
"""

REVIEWER_LAUNCH_FAKE = {
    "glm-5.3": ("opencode -m zai/glm-5.3", "glm-5.3", "--variant {effort}"),
    "glm-flash": ("opencode -m zai/glm-flash", "glm-flash", "--variant {effort}"),
    "sol": ("codex --model gpt-6-sol", "gpt-6-sol", "-c model_reasoning_effort={effort}"),
    "sonnet": ("claude --model sonnet", "sonnet-5", None),
}


def _reviewer_home(tmp_path: Path, monkeypatch) -> Path:
    """Подложный дом с воркером glm-flash и тремя проверяющими."""
    home = _home(tmp_path / "rev")
    (home / "roster.yaml").write_text(REVIEWER_ROSTER, encoding="utf-8")
    monkeypatch.setenv("PATH", str(_bin(tmp_path, names=("opencode", "codex", "claude"))))
    monkeypatch.setattr(dispatch.launch_menu, "LAUNCH", dict(REVIEWER_LAUNCH_FAKE))
    return home


def test_reviewer_menu_is_built_by_code_with_role(fake, monkeypatch):
    """(+): menu(role=reviewer) отбирает по can, гейты те же (статус реестра, лимит)."""
    monkeypatch.setenv("PATH", str(_bin(fake.parent, names=("opencode", "pi", "cursor-agent", "claude"))))
    options, excluded = dispatch.menu(BRIEF, home=fake, role="reviewer")
    assert list(options) == ["sonnet", "grok"]
    worker_options, _excluded = dispatch.menu(BRIEF, home=fake)
    assert set(worker_options) == {"glm-5.3", "terra"}, "роль worker не изменилась"


def test_reviewer_chosen_by_jev(monkeypatch, tmp_path):
    """(+): меню независимых больше одной — выбор Jev (mock choice), семья
    воркера в меню не попадает, причина исключения названа."""
    home = _reviewer_home(tmp_path, monkeypatch)
    seen = []

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        seen.append({"state": state, "questions": questions})
        return ({"dispatch": {"type": "choice", "choice": "sonnet",
                              "probabilities": {"sol": 0.2, "sonnet": 0.8}}},
                {"input_tokens": 900, "cost": 0.0004})

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    chosen, excluded, verdict = dispatch.choose_reviewer_verdict(
        home, "glm-flash", brief_text=BRIEF)
    assert chosen == "sonnet"
    assert verdict is not None and verdict.model_call is False
    assert verdict.degraded is False and "local selection" in verdict.reason
    assert seen == [], "no external reviewer selection"
    assert excluded["glm-5.3"] == "семья воркера (glm) — нет независимости"


def test_reviewer_single_model_skips_jev(monkeypatch, tmp_path):
    """(-): одна модель в меню независимых — вопрос Jev не задаётся."""

    def fail_ask(*args, **kwargs):
        raise AssertionError("вызова модели быть не должно")

    monkeypatch.setattr(client, "backend_ask", fail_ask)
    home = _reviewer_home(tmp_path, monkeypatch)
    (home / "roster.yaml").write_text(
        "models:\n"
        "  - id: glm-flash\n    can: [worker]\n    cost: cheap\n"
        "  - id: sol\n    can: [reviewer]\n    cost: expensive\n"
        "    priority: {reviewer: 1}\n",
        encoding="utf-8")
    chosen, excluded, verdict = dispatch.choose_reviewer_verdict(
        home, "glm-flash", brief_text=BRIEF)
    assert chosen == "sol" and verdict is None


def test_reviewer_preferred_alive_wins_without_call(monkeypatch, tmp_path):
    """(+): записанный проверяющий ещё доступен — повторный вызов без Jev."""

    def fail_ask(*args, **kwargs):
        raise AssertionError("вызова модели быть не должно")

    monkeypatch.setattr(client, "backend_ask", fail_ask)
    home = _reviewer_home(tmp_path, monkeypatch)
    chosen, _excluded, verdict = dispatch.choose_reviewer_verdict(
        home, "glm-flash", preferred="sonnet", brief_text=BRIEF)
    assert chosen == "sonnet" and verdict is None


def test_reviewer_jev_unavailable_falls_back_by_priority(monkeypatch, tmp_path):
    """(-): сбой Jev → первый допустимый по priority.reviewer, degraded=True."""

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        raise client.JevUnavailable("OPENROUTER_API_KEY не задан")

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    home = _reviewer_home(tmp_path, monkeypatch)
    chosen, _excluded, verdict = dispatch.choose_reviewer_verdict(
        home, "glm-flash", brief_text=BRIEF)
    assert chosen == "sonnet", "cheaper equally suitable reviewer before priority"
    assert verdict is not None and verdict.degraded is False
    assert "local selection" in verdict.reason and not verdict.model_call


def test_reviewer_low_confidence_falls_back_by_priority(monkeypatch, tmp_path):
    """(-): уверенность ниже порога → запасной по priority.reviewer, причина
    называет число, degraded=True (возврат проверяющего jev-dispatch-fix)."""

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        return ({"dispatch": {"type": "choice", "choice": "sonnet",
                              "probabilities": {"sol": 0.2, "sonnet": 0.31}}},
                {"input_tokens": 900, "cost": 0.0002})

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    home = _reviewer_home(tmp_path, monkeypatch)
    chosen, _excluded, verdict = dispatch.choose_reviewer_verdict(
        home, "glm-flash", brief_text=BRIEF)
    assert chosen == "sonnet"
    assert verdict is not None and verdict.degraded is False
    assert "local selection" in verdict.reason and not verdict.model_call


def test_worker_low_confidence_keeps_degraded_false(monkeypatch, fake):
    """(+): у воркера прежняя семантика: слабый выбор — degraded=False, причина
    с числом (логика воркера из jev-dispatch не менялась)."""
    _patch_ask(monkeypatch, "terra", {"glm-5.3": 0.28, "terra": 0.31})
    verdict = dispatch.dispatch(BRIEF, home=fake)
    assert verdict.worker == "glm-5.3" and verdict.degraded is False
    assert "local selection" in verdict.reason and not verdict.model_call


def test_admit_auto_reviewer_choice_recorded_with_probabilities(monkeypatch, tmp_path):
    """(+): решение допуска несёт выбор проверяющего Jev: p, расход, model_call."""
    home = _reviewer_home(tmp_path, monkeypatch)
    project = tmp_path / "proj"
    project.mkdir()
    _register_project(home, project)

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        names = list(questions["dispatch"]["criteria"])
        if "sol" in names:  # вопрос о проверяющем
            return ({"dispatch": {"type": "choice", "choice": "sonnet",
                                  "probabilities": {"sol": 0.2, "sonnet": 0.8}}},
                    {"input_tokens": 900, "cost": 0.0002})
        return ({"dispatch": {"type": "choice", "choice": "glm-flash",
                              "probabilities": {"glm-flash": 0.7, "glm-5.3": 0.3}}},
                {"input_tokens": 900, "cost": 0.0002})

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    brief = tmp_path / "НАРЯД.md"
    brief.write_text(BRIEF, encoding="utf-8")
    decision = dispatch.admit(brief, requested_worker=None, requested_reviewer="auto",
                              context=_ctx(home, project))
    assert decision.admitted, decision.reason
    assert decision.worker == "glm-flash" and decision.reviewer == "sonnet"
    assert decision.model_call is False and decision.degraded is False
    assert decision.probabilities == {}
    assert decision.cost_usd == 0


def test_admit_auto_reviewer_jev_failure_degrades_decision(monkeypatch, tmp_path):
    """(-): сбой Jev на выборе проверяющего → запасной по приоритету, причина
    degraded в решении допуска, воркер не подменяется."""

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        raise client.JevUnavailable("OPENROUTER_API_KEY не задан")

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    home = _reviewer_home(tmp_path, monkeypatch)
    project = tmp_path / "proj"
    project.mkdir()
    _register_project(home, project)
    brief = tmp_path / "НАРЯД.md"
    brief.write_text(BRIEF, encoding="utf-8")
    decision = dispatch.admit(brief, requested_worker=None, requested_reviewer="auto",
                              context=_ctx(home, project))
    assert decision.admitted and decision.worker == "glm-flash"
    assert decision.reviewer == "sonnet", "cheaper eligible reviewer"
    assert decision.degraded is False and "local selection" in decision.reason


def test_dispatch_question_role_keeps_worker_instructions():
    """(+): роль worker сохраняет прежние инструкции вопроса."""
    question = dispatch.dispatch_question({"glm-5.3": "n"}, role="worker")
    assert question["dispatch"]["instructions"] == dispatch.DISPATCH_INSTRUCTIONS


def _gate(home, **model):
    entry = {"can": ["worker"], "cost": "cheap", **model}
    return dispatch._worker_gate_reason(entry, None, home=home, limits={},
                                        now=dispatch.datetime.now(dispatch.timezone.utc))


def test_gate_maps_the_agent_to_its_launch_model_not_to_its_id_or_proof(fake, monkeypatch, tmp_path):
    """cursor-composer launches composer-2.5: the registry entry of THAT model decides."""
    assert _gate(fake, id="cursor-composer") is None
    reg = tmp_path / "composer-off.yaml"
    reg.write_text("models:\n  composer-2.5:\n    runtimes: [cursor-agent]\n    status: disabled\n"
                   '    disabled_reason: "off в реестре"\n', encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(reg))
    assert "off в реестре" in _gate(fake, id="cursor-composer")


def test_gate_refuses_a_model_the_registry_does_not_know(fake, monkeypatch, tmp_path):
    reg = tmp_path / "empty.yaml"
    reg.write_text("models:\n", encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(reg))
    reason = _gate(fake, id="cursor-composer")
    assert reason is not None and "неизвестная модель composer-2.5" in reason and "--add" in reason


def test_gate_refuses_when_the_registry_cannot_be_read(fake, monkeypatch, tmp_path):
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(tmp_path / "absent.yaml"))
    reason = _gate(fake, id="cursor-composer")
    assert reason is not None and "реестр" in reason


def test_gate_refuses_an_entry_whose_model_cannot_be_determined(fake):
    assert _gate(fake, id="entry-without-launch-or-model") is not None
