"""Комплекты запуска «полный» и «голый» (#666): данные в реестре (models.yaml, hw_run_kits),
флаг task --kit рядом со школой, сужение контекста только явно и с записью kit в квитанции.

Офлайн: вымышленный roster, фейковый pi и временное хранилище оценок; сеть и реальные CLI
не запускаются (ADR 0001: узкий комплект — выбор оркестратора ради экономии, не ради
безопасности; урезание инструментов ради защиты по-прежнему запрещено).
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402
from test_hw_run import ROSTER, _pi_says, agent_with, fake, plain_env, read  # noqa: E402, F401
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)
from test_hw_scores import read_records, scores_file  # noqa: E402, F401

REPO = Path(hw_run.__file__).resolve().parents[2]
PROGRAMS = ("pi", "opencode2", "agy", "cursor-agent")
# Флаги сужения комплекта bare у pi: без файлов контекста, без скиллов, без MCP (pi --help 28.11).
BARE_PI_NARROW = ("--no-context-files", "--no-skills", "--no-mcp")


@pytest.fixture
def kit_registry(plain_env):
    """Реестр с таблицей комплектов: вымышленные модели + настоящая таблица hw_run_kits
    из models.yaml этого чекаута (комплекты — данные реестра, тест проверяет их же)."""
    path = Path(os.environ["HW_MODEL_REGISTRY"])
    real = yaml.safe_load((REPO / "models.yaml").read_text(encoding="utf-8"))["hw_run_kits"]
    path.write_text(path.read_text(encoding="utf-8")
                    + yaml.safe_dump({"hw_run_kits": real}, allow_unicode=True), encoding="utf-8")
    return plain_env


def _mode_for(cli: str, tmp_path: Path) -> list[str]:
    """opencode2 here is asked in implementation with its own folder (as a kit refusal test needs a mode)."""
    workdir = tmp_path / f"wt-{cli}"
    workdir.mkdir()
    return ["--task-mode", "implementation", "--workdir", str(workdir)] if cli == "opencode2" else []


def _plan(capsys, *flags: str) -> dict:
    """План запуска через CLI (`task --plan-only --json`): ни CLI, ни папки задания."""
    assert hw_run.main(["task", "--plan-only", "--json", *flags]) == 0
    return json.loads(capsys.readouterr().out)


def reviewer_with(cli: str) -> str:
    """Первый агент тестового roster программы cli с ролью reviewer: в review запуск требует роль
    у модели (жёсткая роль только у проверки, решение владельца 30.11 и круг 3)."""
    import yaml

    return next(e["id"] for e in yaml.safe_load(ROSTER)["models"]
                if (e.get("hw_run") or {}).get("cli") == cli and "reviewer" in (e.get("can") or []))


# --- комплекты описаны данными в реестре: одна таблица ------------------------------------------


def test_kits_are_data_in_the_registry():
    table = yaml.safe_load((REPO / "models.yaml").read_text(encoding="utf-8"))["hw_run_kits"]
    assert set(table) == {"full", "bare", "code", "research"}
    assert table["full"]["programs"] == list(hw_run.HW_RUN_CLIS)
    assert not (table["full"].get("flags") or table["full"].get("skills") or table["full"].get("prompt"))
    assert table["bare"]["programs"] == ["pi"]  # agy/cursor-agent/opencode2: механизма сужения нет (#668)
    assert set(BARE_PI_NARROW) <= set(table["bare"]["flags"]["pi"])
    assert table["bare"]["skills"]["pi"] == ["ponytail"]  # --skill <путь> и текст в промпт
    assert "guardrails" in table["bare"]["prompt"]
    # комплекты код и исследование (#667): pi со включёнными MCP и скиллами — данными
    for kit in ("code", "research"):
        assert table[kit]["programs"] == ["pi"]
        assert "guardrails" in table[kit]["prompt"]  # гардрейлы — в каждом комплекте
        assert table[kit]["skills"]["pi"][0] == "ponytail"  # ponytail едет в каждом
    assert table["code"]["mcp"]["pi"] == ["serena", "codegraph"]
    assert table["code"]["skills"]["pi"] == ["ponytail", "tdd"]
    assert table["research"]["mcp"]["pi"] == []  # без MCP-серверов вообще (круг 2 #667)
    assert table["research"]["skills"]["pi"] == ["ponytail"]


def test_bare_unavailable_programs_carry_the_search_record():
    """Для каждой программы без bare реестр записывает результат поиска механизма сужения
    с источником (#668, agy/cursor-agent/opencode2): комплект недоступен, запрос даёт
    отказ с причиной, а не тихий полный запуск. Причина отказа — в kit_entry, здесь —
    данные реестра: источник (--help) у каждой записи.

    Офлайн: --help и конфиг программ на диске 29.11.2026; модель и сеть не запускались.
    Живой замер — отдельная задача координатора (критерий 4 #668)."""
    bare = yaml.safe_load((REPO / "models.yaml").read_text(encoding="utf-8"))["hw_run_kits"]["bare"]
    unavailable = bare.get("unavailable") or {}
    for cli in hw_run.HW_RUN_CLIS:
        note = unavailable.get(cli, "")
        if cli in bare["programs"]:
            assert note == "", cli  # доступной программе запись не нужна
        else:
            assert "--help" in note, cli  # источник проверки в каждой записи


def test_bare_refusal_names_the_recorded_reason():
    """Запрос bare для программы без механизма сужения — отказ, и в нём причина из записи
    реестра (#668, критерий «недоступный комплект — отказ с причиной»)."""
    for cli in hw_run.HW_RUN_CLIS:
        if cli == "pi":
            continue
        with pytest.raises(hw_run.HwRunError) as err:
            hw_run.kit_entry(cli, "bare")
        assert f"недоступен для {cli}" in str(err.value) and "причина: " in str(err.value)
        assert "--help" in str(err.value), cli


# --- полный комплект: прежнее поведение, argv без изменений -------------------------------------


@pytest.mark.parametrize("cli", PROGRAMS)
def test_plan_without_a_kit_is_the_argv_of_today(kit_registry, capsys, tmp_path, cli):
    """План без --kit и с --kit full совпадает и не несёт флагов сужения: прежнее поведение.
    argv прежний (круг 2 #666); в преамбуле добавлен ponytail — он едет в каждом комплекте
    (решение владельца 28.11)."""
    mode = _mode_for(cli, tmp_path)
    without = _plan(capsys, "--agent", agent_with(cli), *mode, "TASK-TEXT")
    with_full = _plan(capsys, "--agent", agent_with(cli), "--kit", "full", *mode, "TASK-TEXT")
    assert with_full == without
    assert without["journal"]["kit"] == "full"
    narrow = {"--no-context-files", "--no-skills", "--no-mcp", "--skill", "--exclude-tools"}
    assert not narrow.intersection(without["argv"]), cli
    assert without["argv"][0] == cli and without["preamble"].endswith("---\n\n")
    if cli == "pi":  # полный комплект: MCP не выключен, все встроенные расширения на месте
        assert [without["argv"][i + 1] for i, a in enumerate(without["argv"]) if a == "-e"] \
            == list(hw_run.PI_BUILTIN_EXTENSIONS)


# --- ponytail в преамбуле каждого комплекта, включая full (решение 28.11) ------------------------


@pytest.mark.parametrize("cli", PROGRAMS)
def test_ponytail_is_in_the_preamble_of_full_and_bare(kit_registry, capsys, tmp_path, cli):
    """Ponytail в преамбуле любого комплекта, включая full (решение владельца 28.11; спека
    #659: «правила безопасности и ponytail в преамбуле есть всегда»); bare — пока только pi."""
    ponytail = hw_run.PONYTAIL_SKILL.read_text(encoding="utf-8").strip()
    mode = _mode_for(cli, tmp_path)
    full = _plan(capsys, "--agent", agent_with(cli), *mode, "TASK-TEXT")
    assert ponytail in full["preamble"]
    assert hw_run.PONYTAIL_SKILL_ID in full["journal"]["skills"]
    if cli == "pi":
        bare = _plan(capsys, "--agent", "glm-pi", "--kit", "bare", "--kit-reason", "механика", "TASK-TEXT")
        assert ponytail in bare["preamble"]
        assert bare["journal"]["skills"].count(hw_run.PONYTAIL_SKILL_ID) == 1  # без дубля текста


# --- гардрейлы в преамбуле каждого комплекта, включая full (спека #659) --------------------------


@pytest.mark.parametrize("cli", PROGRAMS)
def test_full_preamble_carries_the_guardrails(kit_registry, capsys, tmp_path, cli):
    """Гардрейлы входят в каждый комплект (спека #659), включая full: тот же закреплённый
    блок, что у bare, одним текстом и id. В review HOME изолирован — блок едет в самом
    промпте; argv полного комплекта прежний: флагов сужения и --skill нет."""
    guardrails = hw_run.KIT_GUARDRAILS.read_text(encoding="utf-8").strip()
    # opencode2 review тоже идёт (30.11); в review агент несёт роль reviewer (zen-deepseek — воркер,
    # glm-5.3 — ревьюер), в implementation — первый агент программы, как прежде: без роли worker
    # правка идёт с предупреждением (круг 3: жёсткая роль только у проверки)
    modes = (("review", [], reviewer_with(cli)),
             ("implementation", ["--task-mode", "implementation"], agent_with(cli)))
    for task_mode, extra, agent in modes:
        workdir = tmp_path / f"wt-{cli}-{task_mode}"
        workdir.mkdir()
        plan = _plan(capsys, "--agent", agent, *extra,
                     "--workdir", str(workdir), "TASK-TEXT")
        assert plan["journal"]["task_mode"] == task_mode and plan["journal"]["kit"] == "full"
        assert guardrails in plan["preamble"]
        assert hw_run.KIT_GUARDRAILS_ID in plan["preamble"]  # тот же блок, что у bare
        narrow = {"--no-context-files", "--no-skills", "--no-mcp", "--skill"}
        assert not narrow.intersection(plan["argv"]), (cli, task_mode)  # argv прежний
        # у правки к заданию едет граница ответа (владелец 24.12.2026), review без изменений
        task = "TASK-TEXT" + ("" if task_mode == "review" else "\n\n" + hw_run.ANSWER_LIMIT_NOTE)
        assert plan["argv"][-1] == plan["preamble"] + task


# --- голый комплект у pi: флаги сужения, --skill, гардрейлы и ponytail в промпте -----------------


def test_bare_pi_plan_carries_narrow_flags_and_ponytail_skill(kit_registry, capsys):
    plan = _plan(capsys, "--agent", "glm-pi", "--kit", "bare", "--kit-reason", "механика",
                 "--timeout", "10", "TASK-TEXT")
    argv = plan["argv"]
    for flag in BARE_PI_NARROW:
        assert flag in argv
    skill_at = argv.index("--skill")
    assert argv[skill_at + 1] == str(hw_run.PONYTAIL_SKILL)
    assert argv.count("--skill") == 1
    # обход подтверждений и прежние инструменты на месте при любом комплекте
    assert "--approve" in argv and "--no-extensions" in argv
    assert argv[argv.index("--tools") + 1] == ",".join(hw_run.PI_TOOLS)
    # MCP при --no-mcp не включается обратно (круг 2 #666): -e builtin:mcp не едет,
    # остальные встроенные расширения остаются
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-e"] == ["builtin:codemode", "builtin:tool-search"]
    assert "builtin:mcp" not in argv
    assert "NEVER-FLAG" not in argv and "--no-approve" not in argv
    # промпт: школа + гардрейлы + ponytail уровня full, задача последним аргументом
    guardrails = hw_run.KIT_GUARDRAILS.read_text(encoding="utf-8")
    ponytail = hw_run.PONYTAIL_SKILL.read_text(encoding="utf-8")
    preamble = plan["preamble"]
    assert guardrails.strip() in preamble and ponytail.strip() in preamble
    assert hw_run.SCHOOL_PRIORITY in preamble and preamble.endswith("---\n\n")
    assert argv[-1] == preamble + "TASK-TEXT"
    assert plan["preamble_bytes"] == len(preamble.encode("utf-8"))
    journal = plan["journal"]
    assert journal["kit"] == "bare" and journal["prompt"] == "TASK-TEXT"
    assert journal["skills"] == [hw_run._school_skill("ecc")[1], hw_run.PONYTAIL_SKILL_ID]


def test_bare_pi_plan_does_not_promise_disabled_context_sources(kit_registry, capsys):
    """context_sources — что программа прочитает на старте (#664): bare отключает AGENTS.md
    (--no-context-files) и каталоги навыков (--no-skills), и план не обещает отключённое;
    у full список прежний."""
    bare = _plan(capsys, "--agent", "glm-pi", "--kit", "bare", "--kit-reason", "механика", "TASK-TEXT")
    assert bare["context_sources"] == []  # все известные источники pi bare отключает
    full = _plan(capsys, "--agent", "glm-pi", "TASK-TEXT")
    assert full["context_sources"] == list(hw_run.CONTEXT_SOURCES["pi"])


def test_bare_preamble_keeps_the_school_text(kit_registry, capsys):
    """Комплект — третья часть запуска рядом со школой: текст школы едет и в bare."""
    plain = _plan(capsys, "--agent", "glm-pi", "TASK-TEXT")
    bare = _plan(capsys, "--agent", "glm-pi", "--kit", "bare", "--kit-reason", "механика", "TASK-TEXT")
    school_part = plain["preamble"][: -len("---\n\n")]  # текст школы без финального разделителя
    assert school_part in bare["preamble"]


# --- узкий комплект требует записанную причину выбора (ADR 0001, круг 2 #666) --------------------


def test_bare_without_a_reason_is_refused_before_any_job(kit_registry, plain_env, capsys):
    """Узкий комплект — только явный выбор оркестратора С ЗАПИСЬЮ причины: bare без
    --kit-reason — отказ с кодом 2 до задания, процесса и чтения промпта."""
    fake(plain_env, "pi", _pi_says("ok"))
    assert hw_run.main(["task", "--agent", "glm-pi", "--kit", "bare", "hi"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert "--kit-reason" in out["error"]
    assert list(hw_run.jobs_root().glob("job-*")) == []
    assert hw_run.main(["task", "--agent", "glm-pi", "--plan-only", "--json", "--kit", "bare", "hi"]) == 2
    assert "--kit-reason" in json.loads(capsys.readouterr().out)["error"]
    assert not hw_run.jobs_root().exists()


@pytest.mark.parametrize("reason", ["x" * 257, "с переводом\nстроки", "табуляция\tвнутри"])
def test_a_malformed_kit_reason_is_refused(kit_registry, capsys, reason):
    """Текст причины — правило причин хранилища оценок: до 256 знаков, без управляющих;
    значение в отказе не повторяется (в причине может быть секрет)."""
    assert hw_run.main(["task", "--agent", "glm-pi", "--kit", "bare", "--kit-reason", reason, "hi"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["error"].startswith("--kit-reason")
    assert reason not in out
    # с full причина не требуется, но явная проверяется тем же правилом
    assert hw_run.main(["task", "--agent", "glm-pi", "--kit-reason", reason, "hi"]) == 2


def test_kit_reason_rides_the_plan_journal(kit_registry, capsys):
    """Причина выбора пишется в журнал плана рядом с kit (kit_reason): у bare она обязательна,
    у full необязательна, но явная пишется; без --kit-reason в журнале null."""
    bare = _plan(capsys, "--agent", "glm-pi", "--kit", "bare", "--kit-reason", "механика", "TASK-TEXT")
    assert bare["journal"]["kit"] == "bare" and bare["journal"]["kit_reason"] == "механика"
    chosen = _plan(capsys, "--agent", "glm-pi", "--kit", "full", "--kit-reason", "на всякий случай", "TASK-TEXT")
    assert chosen["journal"]["kit"] == "full" and chosen["journal"]["kit_reason"] == "на всякий случай"
    without = _plan(capsys, "--agent", "glm-pi", "TASK-TEXT")
    assert without["journal"]["kit"] == "full" and without["journal"]["kit_reason"] is None


def test_a_reason_of_256_chars_is_accepted(kit_registry, capsys):
    reason = "п" * 256
    plan = _plan(capsys, "--agent", "glm-pi", "--kit", "bare", "--kit-reason", reason, "T")
    assert plan["journal"]["kit_reason"] == reason


# --- отказы: неизвестный комплект и недоступный для программы — без подмены на full -------------


@pytest.mark.parametrize("flag", ["--kit"])
def test_unknown_kit_is_refused_before_any_job(kit_registry, plain_env, capsys, flag):
    fake(plain_env, "pi", _pi_says("ok"))
    assert hw_run.main(["task", "--agent", "glm-pi", flag, "bogus-kit", "hi"]) == 2
    out = capsys.readouterr().out
    assert json.loads(out) == {"error": "неизвестный комплект", "known": ["bare", "code", "full", "research"]}
    assert "bogus-kit" not in out  # значение не повторяется: опечатка может быть секретом
    assert list(hw_run.jobs_root().glob("job-*")) == []


def test_unknown_kit_refuses_the_plan_too(kit_registry, capsys):
    assert hw_run.main(["task", "--agent", "glm-pi", "--plan-only", "--json", "--kit", "bogus", "hi"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "неизвестный комплект"
    assert not hw_run.jobs_root().exists()


@pytest.mark.parametrize("cli", ["opencode2", "agy", "cursor-agent"])
def test_bare_is_refused_for_programs_without_it(kit_registry, plain_env, tmp_path, capsys, cli):
    """bare у программы без флагов сужения — отказ с причиной до задания и процесса,
    без подмены на full."""
    argv_flags = ["task", "--agent", agent_with(cli), "--plan-only", "--json", "--kit", "bare",
                  "--kit-reason", "механика", *_mode_for(cli, tmp_path), "T"]
    assert hw_run.main(argv_flags) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "refused" and "bare" in out["reason"] and cli in out["reason"]
    assert not hw_run.jobs_root().exists()


@pytest.mark.parametrize("kit", ["code", "research"])
@pytest.mark.parametrize("cli", ["opencode2", "agy", "cursor-agent"])
def test_code_and_research_are_refused_for_programs_without_them(kit_registry, plain_env, tmp_path, capsys, cli, kit):
    """Комплекты #667 пока собраны только для pi: другой программе — отказ без подмены."""
    argv_flags = ["task", "--agent", agent_with(cli), "--plan-only", "--json", "--kit", kit,
                  "--kit-reason", "механика", *_mode_for(cli, tmp_path), "T"]
    assert hw_run.main(argv_flags) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "refused" and kit in out["reason"] and cli in out["reason"]
    assert not hw_run.jobs_root().exists()


def test_bare_refusal_at_the_api_level(kit_registry, monkeypatch, tmp_path):
    import pytest
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("provider started"))
    with pytest.raises(hw_run.HwRunError, match="недоступен"):
        hw_run.run_task(agent_with("opencode2"), "hi", kit="bare", kit_reason="механика",
                        task_mode="implementation", workdir=tmp_path, timeout_s=10, start_timeout_s=5)
    with pytest.raises(hw_run.HwRunError, match="неизвестный комплект"):
        hw_run.run_task("glm-pi", "hi", kit="nope", timeout_s=10, start_timeout_s=5)
    with pytest.raises(hw_run.HwRunError, match="--kit-reason"):
        hw_run.run_task("glm-pi", "hi", kit="bare", timeout_s=10, start_timeout_s=5)


# --- квитанции и хранилище оценок ---------------------------------------------------------------


def test_kit_lands_in_receipts_and_scores_store(kit_registry):
    fake(kit_registry, "pi", _pi_says("ok"))
    bare = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5, kit="bare", kit_reason="механика")
    full = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
    assert bare["status"] == "ok" and full["status"] == "ok"
    for result, expected in ((bare, "bare"), (full, "full")):
        job = Path(result["job_dir"])
        reason = "механика" if expected == "bare" else None
        for name in ("request.json", "status.json", "result.json"):
            assert read(job, name)["kit"] == expected
            assert read(job, name)["kit_reason"] == reason
    assert [r["kit"] for r in read_records()] == ["bare", "full"]
    assert all(r.get("kit_reason") is None for r in read_records())  # причина — в квитанции, не в оценках


def test_launch_error_keeps_the_kit(kit_registry, monkeypatch):
    """Отказ запуска не теряет комплект: result.json и status.json показывают bare."""
    monkeypatch.setenv("PATH", str(kit_registry))  # pi отсутствует: отказ запуска
    result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5, kit="bare", kit_reason="механика")
    assert result["status"] == "failed" and result["reason"] == "launch_error"
    assert result["kit"] == "bare"
    job = Path(result["job_dir"])
    assert read(job, "status.json")["kit"] == "bare"
    assert read(job, "result.json")["kit"] == "bare"


def test_route_refusal_record_carries_the_kit(kit_registry):
    hw_scores.record_refusal("glm-pi", "glm-5.3-flash", "review refused (confinement: probe)",
                             "review", "bugfix", "ecc", kit="bare")
    record = read_records()[-1]
    assert record["status"] == "refused" and record["kit"] == "bare"


# --- разрез stats по комплектам -----------------------------------------------------------------


def test_stats_cut_by_kits(kit_registry, capsys):
    """Разрез по комплектам — по образцу школы (#665): старые записи без поля — «неизвестно»,
    не теряются и не переписываются; refusal считается как запуск."""
    hw_scores.append_record({"ts": 1.0, "kind": "run", "job_id": "job-old", "repo": "proj",
                             "agent": "glm-pi", "model": "glm-5.3-flash", "effort": "high",
                             "task_type": "review", "status": "ok", "rc": 0})  # запись до комплектов
    fake(kit_registry, "pi", _pi_says("ok"))
    hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5, kit="bare", kit_reason="механика")
    hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)  # full по умолчанию
    records = hw_scores.read_records()
    scoring = {**hw_scores.DEFAULT_SCORING, "target_shares": {}}
    data = hw_scores.compute_stats(records, scoring)
    assert data["kits"] == [{"kit": "bare", "runs": 1}, {"kit": "full", "runs": 1},
                            {"kit": "неизвестно", "runs": 1}]
    assert "запусков по комплектам: bare 1, full 1, неизвестно 1" in hw_scores.render_stats(data)


def test_a_record_with_a_malformed_kit_is_skipped_by_the_reader():
    """Комплект в записи — строка-идентификатор; чужая форма пропускается читателем, как у ключей."""
    assert hw_scores._well_formed({"ts": 1, "kind": "run", "kit": "bare"})
    assert not hw_scores._well_formed({"ts": 1, "kind": "run", "kit": "bad kit"})
    assert not hw_scores._well_formed({"ts": 1, "kind": "run", "kit": 7})


# --- скилл ponytail и гардрейлы закреплены, как скиллы школ --------------------------------------




def test_guardrails_are_pinned_short_and_keep_only_the_listed_rules():
    import hashlib
    data = hw_run.KIT_GUARDRAILS.read_bytes()
    assert 0 < len(data) <= hw_run.SCHOOL_SKILL_LIMIT  # короткий текст-файл
    assert hashlib.sha256(data).hexdigest() == hw_run.KIT_GUARDRAILS_SHA256
    text = data.decode("utf-8")
    assert "push в main" in text  # запрет прямого push в main
    assert "gbrain" in text  # запрет удаления записей gbrain
    assert "Правила проекта" in text  # приоритет правил проекта
    assert "секрет" in text.lower()  # правила безопасности
    assert "git stash" in text  # запрет git stash: список stash общий у всех worktree репозитория


# --- комплекты «код» и «исследование» для pi (#667): план несёт ровно описанный состав ---------


CODE_EXCLUDE = "mcp__gbrain__*,mcp__graphify__*,mcp__rea__*"




@pytest.mark.parametrize("task_mode,mode_flags", [
    ("review", ()),
    ("implementation", ("--task-mode", "implementation")),
])
def test_code_pi_plan_carries_serena_codegraph_and_tdd(kit_registry, capsys, tmp_path, task_mode, mode_flags):
    """План комплекта «код»: mcp_servers — то, что допускает этот запуск (#667): serena+codegraph в обоих режимах (оба в MCP_ALLOW, переживают песочницу
    ревью), остальные серверы выключены --exclude-tools по именам инструментов
    mcp__<сервер>__*; скиллы ровно tdd+ponytail (--no-skills + --skill), правила проекта
    остаются (AGENTS.md не отключается)."""
    extra = list(mode_flags)
    if "--task-mode" in extra:  # implementation требует явную рабочую папку
        workdir = tmp_path / f"wt-code-{task_mode}"
        workdir.mkdir()
        extra += ["--workdir", str(workdir)]
    plan = _plan(capsys, "--agent", "glm-pi", "--kit", "code", "--kit-reason", "правки кода",
                 *extra, "TASK-TEXT")
    argv = plan["argv"]
    assert plan["journal"]["task_mode"] == task_mode
    assert plan["mcp_servers"] == ["serena", "codegraph"]
    assert argv[argv.index("--exclude-tools") + 1] == CODE_EXCLUDE
    assert argv.count("--exclude-tools") == 1
    assert "--no-skills" in argv
    assert "--no-mcp" not in argv and "--no-context-files" not in argv
    assert argv.count("--skill") == 2
    assert {argv[i + 1] for i, a in enumerate(argv) if a == "--skill"} \
        == {str(hw_run.PONYTAIL_SKILL), str(hw_run.TDD_SKILL_DIR)}
    # обход подтверждений, инструменты и встроенные расширения — как у полного комплекта
    assert "--approve" in argv and "--no-extensions" in argv
    assert argv[argv.index("--tools") + 1] == ",".join(hw_run.PI_TOOLS)
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-e"] == list(hw_run.PI_BUILTIN_EXTENSIONS)
    assert "NEVER-FLAG" not in argv and "--no-approve" not in argv
    # правила проекта остаются (AGENTS.md не отключается); каталоги скиллов отключены
    # (--no-skills): скиллы комплекта едут файлами --skill — план не обещает отключённое
    assert plan["context_sources"] == ["AGENTS.md (рабочая папка и родители)", "~/.pi/agent/AGENTS.md"]
    # промпт: школа + гардрейлы + ponytail + tdd, задача последним аргументом
    preamble = plan["preamble"]
    assert hw_run.KIT_GUARDRAILS.read_text(encoding="utf-8").strip() in preamble
    assert hw_run.PONYTAIL_SKILL.read_text(encoding="utf-8").strip() in preamble
    assert hw_run.TDD_SKILL.read_text(encoding="utf-8").strip() in preamble
    task = "TASK-TEXT" + ("" if task_mode == "review" else "\n\n" + hw_run.ANSWER_LIMIT_NOTE)
    assert preamble.endswith("---\n\n") and argv[-1] == plan["preamble"] + task
    assert plan["preamble_bytes"] == len(preamble.encode("utf-8"))
    journal = plan["journal"]
    assert journal["kit"] == "code" and journal["kit_reason"] == "правки кода"
    assert journal["prompt"] == "TASK-TEXT"
    assert journal["skills"] == [hw_run._school_skill("ecc")[1], hw_run.PONYTAIL_SKILL_ID, hw_run.TDD_SKILL_ID]


def test_research_pi_plan_has_no_mcp_servers(kit_registry, capsys, tmp_path):
    """План комплекта «исследование»: без MCP-серверов вообще (круг 2 #667) — в
    implementation и в review план показывает []; веб pi берёт встроенными инструментами
    (bash: curl/wget по публичным страницам); rea — инструменты обратной разработки, не
    веб. Скиллы ровно ponytail."""
    workdir = tmp_path / "wt-research"
    workdir.mkdir()
    modes = (("review", ()),
             ("implementation", ("--task-mode", "implementation", "--workdir", str(workdir))))
    for task_mode, extra in modes:
        plan = _plan(capsys, "--agent", "glm-pi", "--kit", "research", "--kit-reason", "разведка",
                     *extra, "TASK-TEXT")
        argv = plan["argv"]
        assert plan["journal"]["task_mode"] == task_mode
        assert plan["mcp_servers"] == []  # ни одного сервера в обоих режимах
        # --no-mcp, не --exclude-tools: скрытые инструменты не мешали pi стартовать серверы
        # (круг 3 #667); при --no-mcp не едет и расширение builtin:mcp
        assert "--no-skills" in argv and "--no-mcp" in argv and "--exclude-tools" not in argv
        assert "builtin:mcp" not in argv
        assert argv.count("--skill") == 1
        assert argv[argv.index("--skill") + 1] == str(hw_run.PONYTAIL_SKILL)
        assert plan["context_sources"] == ["AGENTS.md (рабочая папка и родители)", "~/.pi/agent/AGENTS.md"]
        preamble = plan["preamble"]
        assert hw_run.KIT_GUARDRAILS.read_text(encoding="utf-8").strip() in preamble
        assert hw_run.PONYTAIL_SKILL.read_text(encoding="utf-8").strip() in preamble
        assert hw_run.TDD_SKILL.read_text(encoding="utf-8").strip() not in preamble
        task = "TASK-TEXT" + ("" if task_mode == "review" else "\n\n" + hw_run.ANSWER_LIMIT_NOTE)
        assert argv[-1] == preamble + task
        assert plan["journal"]["skills"] == [hw_run._school_skill("ecc")[1], hw_run.PONYTAIL_SKILL_ID]


def test_plan_mcp_servers_shows_only_survivors_of_the_review_scrub(kit_registry, capsys, tmp_path):
    """Общее правило (круг 2 #667): mcp_servers плана = состав комплекта после его флагов
    --exclude-tools и после песочницы ревью (scrub_mcp оставляет только MCP_ALLOW).
    Вымышленный комплект с rea показывает разницу режимов: в implementation — состав
    комплекта, в review — только пережившие scrub (rea стирается, serena остаётся)."""
    registry = Path(os.environ["HW_MODEL_REGISTRY"])
    table = yaml.safe_load(registry.read_text(encoding="utf-8"))
    table["hw_run_kits"]["probe"] = {
        "programs": ["pi"],
        "flags": {"pi": ["--no-skills", "--exclude-tools", "mcp__gbrain__*,mcp__graphify__*"]},
        "skills": {"pi": ["ponytail"]},
        "prompt": ["guardrails"],
        "mcp": {"pi": ["serena", "rea"]},
    }
    registry.write_text(yaml.safe_dump(table, allow_unicode=True), encoding="utf-8")
    workdir = tmp_path / "wt-probe"
    workdir.mkdir()
    review = _plan(capsys, "--agent", "glm-pi", "--kit", "probe", "--kit-reason", "проба", "TASK-TEXT")
    assert review["mcp_servers"] == ["serena"]  # rea стирает песочница ревью
    impl = _plan(capsys, "--agent", "glm-pi", "--kit", "probe", "--kit-reason", "проба",
                 "--task-mode", "implementation", "--workdir", str(workdir), "TASK-TEXT")
    assert impl["mcp_servers"] == ["serena", "rea"]  # без песочницы — состав комплекта


def test_full_plan_shows_no_mcp_cut(kit_registry, capsys):
    """Полный комплект ничего не выключает: состав MCP не объявляется (всё настроенное)."""
    plan = _plan(capsys, "--agent", "glm-pi", "TASK-TEXT")
    assert plan["mcp_servers"] is None
    bare = _plan(capsys, "--agent", "glm-pi", "--kit", "bare", "--kit-reason", "механика", "TASK-TEXT")
    assert bare["mcp_servers"] == []  # --no-mcp: ни одного сервера


# --- настроенные серверы в плане: mcp_servers_configured (#680) ----------------------------------


@pytest.mark.parametrize("mode,config,expected", [
    ("review", '{"mcpServers":{"codegraph":{"command":"codegraph","args":null}}}', []),
    ("implementation", '{"mcpServers":{"codegraph":{"url":"https://example.invalid:65536/mcp"}}}', []),
    ("implementation", '{"mcpServers":{"codegraph":{"url":"https://example.invalid/mcp","oauth":{"callbackUrl":"http://localhost:8765/callback","callbackPort":8766}}}}', []),
    ("implementation", '{"mcpServers":{"codegraph":{"command":"codegraph"}},"ignored":NaN}', None),
    ("implementation", '{"mcpServers":{"serena":false,"codegraph":{"command":"codegraph"}}}', ["codegraph"]),
])
def test_lower_bound_review_regressions(kit_registry, capsys, tmp_path, monkeypatch, mode, config, expected):
    _trusted_tools(monkeypatch)
    _home_mcp_config({}, text=config)
    assert _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", mode)["mcp_servers_configured"] == expected


def test_no_mcp_ignores_invalid_config(kit_registry, capsys, tmp_path):
    _home_mcp_config({}, text="not json")
    assert _plan_with_code_kit(capsys, tmp_path, "research")["mcp_servers_configured"] == []


def test_special_file_is_unknown():
    # Limit the old unbounded reader in a child so the regression cannot exhaust the host.
    script = ("import resource,sys; resource.setrlimit(resource.RLIMIT_AS,(128*1024*1024,)*2); "
              "sys.path.insert(0,sys.argv[1]); import hw_run; from pathlib import Path; "
              "assert hw_run._mcp_file_servers(Path('/proc/self', 'root', 'dev', 'zero'))[0] == 'unknown'")
    result = subprocess.run([sys.executable, "-c", script, str(Path(hw_run.__file__).parent)],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr



SERENA_SHA = "0123456789abcdef0123456789abcdef01234567"
SERENA_FROM = f"git+https://github.com/oraios/serena@{SERENA_SHA}"
SERENA_ARGS = ["--from", SERENA_FROM, "serena", "start-mcp-server"]


def _trusted_tools(monkeypatch):
    """Доверенные команды под подложным HOME (plain_env): настоящие файлы uvx/codegraph в
    ~/.local/bin (папка из HOME_RO), PATH показывает на них — их оставляет scrub_mcp."""
    tools = Path(os.environ["HOME"]) / ".local" / "bin"
    tools.mkdir(parents=True, exist_ok=True)
    for name in ("uvx", "codegraph"):
        tool = tools / name
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")


def _home_mcp_config(servers: dict, text: str | None = None) -> Path:
    """MCP-конфиг pi под подложным HOME: файл из MCP_LOAD_FILES (вымышленные значения)."""
    path = Path(os.environ["HOME"]) / ".pi" / "agent" / "mcp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text is not None else json.dumps({"mcpServers": servers}), encoding="utf-8")
    return path


def _plan_with_code_kit(capsys, tmp_path, kit: str = "code", *extra: str) -> dict:
    """План комплекта «код» со своей рабочей папкой (не cwd чекаута)."""
    workdir = tmp_path / "wt"
    workdir.mkdir(exist_ok=True)
    return _plan(capsys, "--agent", "glm-pi", "--kit", kit, "--kit-reason", "проба",
                 "--workdir", str(workdir), *extra, "TASK-TEXT")


def test_review_plan_counts_configured_servers_that_survive_the_scrub(kit_registry, capsys, tmp_path, monkeypatch):
    """Поле mcp_servers_configured (круг 4 #680): в review считаются только серверы, которых
    оставит scrub_mcp. serena с доверённой командой настроена — поле ["serena"], хотя
    верхняя граница mcp_servers — ["serena", "codegraph"] (codegraph в конфиге нет)."""
    _trusted_tools(monkeypatch)
    _home_mcp_config({"serena": {"command": "uvx", "args": SERENA_ARGS}})
    plan = _plan_with_code_kit(capsys, tmp_path)
    assert plan["mcp_servers"] == ["serena", "codegraph"]
    assert plan["mcp_servers_configured"] == ["serena"]


def test_review_plan_drops_a_configured_server_with_a_foreign_command(kit_registry, capsys, tmp_path):
    """serena с командой вне доверенных папок: scrub_mcp её сотрёт при запуске — в поле её нет."""
    foreign = tmp_path / "x" / "uvx"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("#!/bin/sh\nexit 0\n")
    foreign.chmod(0o755)
    _home_mcp_config({"serena": {"command": str(foreign), "args": SERENA_ARGS}})
    plan = _plan_with_code_kit(capsys, tmp_path)
    assert plan["mcp_servers"] == ["serena", "codegraph"]
    assert plan["mcp_servers_configured"] == []


def test_review_plan_counts_codegraph_when_serena_is_absent(kit_registry, capsys, tmp_path, monkeypatch):
    """serena в конфиге нет, настроен только codegraph — поле ["codegraph"]."""
    _trusted_tools(monkeypatch)
    _home_mcp_config({"codegraph": {"command": "codegraph", "args": ["serve", "--mcp"]}})
    plan = _plan_with_code_kit(capsys, tmp_path)
    assert plan["mcp_servers_configured"] == ["codegraph"]


def test_implementation_plan_counts_configured_servers_without_the_scrub(kit_registry, capsys, tmp_path, monkeypatch):
    """В implementation конфиг не чистится: имя вне MCP_ALLOW (вымышленный rea) в конфиге и
    в комплекте попадает в поле; в review тот же конфиг даёт только serena."""
    registry = Path(os.environ["HW_MODEL_REGISTRY"])
    table = yaml.safe_load(registry.read_text(encoding="utf-8"))
    table["hw_run_kits"]["probe"] = {
        "programs": ["pi"],
        "flags": {"pi": ["--no-skills"]},
        "skills": {"pi": ["ponytail"]},
        "prompt": ["guardrails"],
        "mcp": {"pi": ["serena", "rea"]},
    }
    registry.write_text(yaml.safe_dump(table, allow_unicode=True), encoding="utf-8")
    _trusted_tools(monkeypatch)
    _home_mcp_config({"serena": {"command": "uvx", "args": SERENA_ARGS}, "rea": {"command": "x"}})
    impl = _plan_with_code_kit(capsys, tmp_path, "probe", "--task-mode", "implementation")
    assert impl["mcp_servers"] == ["serena", "rea"]  # без песочницы — состав комплекта
    assert impl["mcp_servers_configured"] == ["serena", "rea"]
    review = _plan_with_code_kit(capsys, tmp_path, "probe")
    assert review["mcp_servers"] == ["serena"]  # rea стирает песочница ревью
    assert review["mcp_servers_configured"] == ["serena"]


def test_an_unreadable_mcp_config_shows_unknown_configured_servers(kit_registry, capsys, tmp_path):
    """Конфиг с mcp, который не разбирается: поле None («неизвестно»), план строится без
    исключения, граница mcp_servers не меняется."""
    _home_mcp_config({}, text="{mcpServers: not json")
    plan = _plan_with_code_kit(capsys, tmp_path)
    assert plan["mcp_servers"] == ["serena", "codegraph"]
    assert plan["mcp_servers_configured"] is None


def test_a_full_kit_announces_no_configured_servers(kit_registry, capsys):
    """Полный комплект не объявляет состав MCP: оба поля None."""
    plan = _plan(capsys, "--agent", "glm-pi", "TASK-TEXT")
    assert plan["mcp_servers"] is None and plan["mcp_servers_configured"] is None


def test_the_configured_field_carries_names_only(kit_registry, capsys, tmp_path, monkeypatch):
    """В поле плана нет команд и аргументов серверов — только имена."""
    _trusted_tools(monkeypatch)
    _home_mcp_config({"serena": {"command": "uvx", "args": SERENA_ARGS},
                      "codegraph": {"command": "codegraph", "args": ["serve", "--mcp"]}})
    plan = _plan_with_code_kit(capsys, tmp_path)
    assert plan["mcp_servers_configured"] == ["serena", "codegraph"]
    field = json.dumps(plan["mcp_servers_configured"])
    assert SERENA_FROM not in field and "uvx" not in field and "start-mcp-server" not in field
    assert SERENA_FROM not in json.dumps(plan)


# --- поле считает только файлы загрузки программы; испорченный конфиг — None (круг 5 #680) -------


@pytest.mark.parametrize("args", [1, "x"], ids=["args-int", "args-str"])
def test_a_broken_args_type_shows_unknown_servers(kit_registry, capsys, tmp_path, monkeypatch, args):
    """Находка A круга 5 (#680): испорченный тип args в записи конфига — план строится,
    поле None: состав неизвестен, TypeError/ValueError предиката не роняет plan_launch."""
    _trusted_tools(monkeypatch)
    _home_mcp_config({"codegraph": {"command": "codegraph", "args": args}})
    plan = _plan_with_code_kit(capsys, tmp_path)
    assert plan["mcp_servers"] == ["serena", "codegraph"]
    assert plan["mcp_servers_configured"] == (None if isinstance(args, int) else [])


def test_non_object_records_show_unknown_servers(kit_registry, capsys, tmp_path, monkeypatch):
    """Запись-не-объект — не объект там, где ждём объект: поле None в обоих режимах, план
    строится (на fd9382ef записи молча пропускались — поле []). Неверная ФОРМА файла
    (mcpServers не объект) — другой случай: pi не грузит файл целиком, но состав известен,
    см. test_a_file_form_error_hides_its_servers (#703)."""
    _trusted_tools(monkeypatch)
    _home_mcp_config({"codegraph": "codegraph"})
    assert _plan_with_code_kit(capsys, tmp_path)["mcp_servers_configured"] == []
    impl = _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")
    assert impl["mcp_servers_configured"] == []


def test_a_config_pi_does_not_load_is_not_counted(kit_registry, capsys, tmp_path, monkeypatch):
    """Находка B круга 5 (#680): codegraph объявлен только в .cursor/mcp.json проекта —
    pi его не загружает (MCP_LOAD_FILES), в поле его нет в обоих режимах; поле не None."""
    _trusted_tools(monkeypatch)
    workdir = tmp_path / "wt"
    (workdir / ".cursor").mkdir(parents=True, exist_ok=True)
    (workdir / ".cursor" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"codegraph": {"command": "codegraph", "args": ["serve", "--mcp"]}}}),
        encoding="utf-8")
    assert _plan_with_code_kit(capsys, tmp_path)["mcp_servers_configured"] == []
    impl = _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")
    assert impl["mcp_servers_configured"] == []


def test_the_project_pi_config_counts_by_the_same_rules(kit_registry, capsys, tmp_path, monkeypatch):
    """Проектный .pi/mcp.json — файл загрузки pi (#680): implementation считает имя без
    предиката (даже с чужой командой); в review решает mcp_server_allowed."""
    _trusted_tools(monkeypatch)
    foreign = tmp_path / "x" / "uvx"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("#!/bin/sh\nexit 0\n")
    foreign.chmod(0o755)
    config = tmp_path / "wt" / ".pi" / "mcp.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"mcpServers": {"codegraph": {"command": str(foreign)}}}), encoding="utf-8")
    impl = _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")
    assert impl["mcp_servers_configured"] == ["codegraph"]
    assert _plan_with_code_kit(capsys, tmp_path)["mcp_servers_configured"] == []
    config.write_text(
        json.dumps({"mcpServers": {"codegraph": {"command": "codegraph", "args": ["serve", "--mcp"]}}}),
        encoding="utf-8")
    assert _plan_with_code_kit(capsys, tmp_path)["mcp_servers_configured"] == ["codegraph"]


CODEGRAPH = {"command": "codegraph", "args": ["serve", "--mcp"]}


def test_a_project_config_at_the_repo_root_is_not_counted(kit_registry, capsys, tmp_path, monkeypatch):
    """Возврат 2 по #680: workdir (tmp_path/wt) — подпапка git-репозитория, codegraph объявлен
    только в корневом .pi/mcp.json. Загрузчик pi 1.7.0 читает проектный файл лишь в своей
    рабочей папке (extensions/mcp/config.js: join(cwd, ".pi", "mcp.json")), корень не читает —
    в поле его нет в обоих режимах (на 96aadadd поле обещало ["codegraph"])."""
    _trusted_tools(monkeypatch)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".pi").mkdir()
    (tmp_path / ".pi" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"codegraph": CODEGRAPH}}), encoding="utf-8")
    assert _plan_with_code_kit(capsys, tmp_path)["mcp_servers_configured"] == []
    impl = _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")
    assert impl["mcp_servers_configured"] == []


def test_a_project_config_in_a_subfolder_workdir_is_counted(kit_registry, capsys, tmp_path, monkeypatch):
    """Тот же репозиторий с подпапкой-workdir: сервер в workdir/.pi/mcp.json — файл, который pi
    читает, имя в поле (правка читает рабочую папку, а не отказалась от проектного файла)."""
    _trusted_tools(monkeypatch)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    config = tmp_path / "wt" / ".pi" / "mcp.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"mcpServers": {"codegraph": CODEGRAPH}}), encoding="utf-8")
    impl = _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")
    assert impl["mcp_servers_configured"] == ["codegraph"]


def test_an_unreadable_home_config_shows_unknown_servers(kit_registry, capsys, tmp_path, monkeypatch):
    """Находка C круга 5 (#680): отказ чтения домашнего конфига (PermissionError) — поле
    None, не тихий частичный список; план строится."""
    _trusted_tools(monkeypatch)
    path = _home_mcp_config({"codegraph": {"command": "codegraph", "args": ["serve", "--mcp"]}})
    real_open = os.open

    def denied(file, *args, **kwargs):
        if file == path.name and kwargs.get("dir_fd") is not None:
            raise PermissionError(13, "permission denied")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(os, "open", denied)
    plan = _plan_with_code_kit(capsys, tmp_path)
    assert plan["mcp_servers_configured"] is None


def test_without_a_home_config_the_field_is_known_empty(kit_registry, capsys, tmp_path):
    """Домашнего mcp.json нет — не ошибка: имена известны, их нет ([]), не None."""
    assert _plan_with_code_kit(capsys, tmp_path)["mcp_servers_configured"] == []


def test_a_symlinked_config_shows_unknown_servers(kit_registry, capsys, tmp_path):
    """Символическая ссылка вместо mcp.json — состав неизвестен (None), план строится."""
    agent = Path(os.environ["HOME"]) / ".pi" / "agent"
    agent.mkdir(parents=True)
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    (agent / "mcp.json").symlink_to(target)
    plan = _plan_with_code_kit(capsys, tmp_path)
    assert plan["mcp_servers_configured"] is None


def test_a_program_without_a_load_table_shows_unknown_servers(kit_registry, capsys, tmp_path, monkeypatch):
    """Программы вне MCP_LOAD_FILES (cursor-agent, agy, opencode2): список загрузки не
    описан — поле None, даже когда конфиг на диске есть (на fd9382ef cursor-agent читал
    весь ~/.cursor и находил сервер, которого pi не загрузил бы)."""
    _trusted_tools(monkeypatch)
    cursor = Path(os.environ["HOME"]) / ".cursor"
    cursor.mkdir(parents=True)
    (cursor / "mcp.json").write_text(
        json.dumps({"mcpServers": {"codegraph": {"command": "codegraph", "args": ["serve", "--mcp"]}}}),
        encoding="utf-8")
    for cli in ("cursor-agent", "agy", "opencode2"):
        assert hw_run.configured_mcp_servers(cli, "review", tmp_path) is None


def _project_mcp_config(tmp_path, servers: dict, text: str | None = None) -> Path:
    """Проектный mcp-конфиг pi в workdir плана (tmp_path/wt): файл из MCP_LOAD_FILES."""
    path = tmp_path / "wt" / ".pi" / "mcp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text is not None else json.dumps({"mcpServers": servers}), encoding="utf-8")
    return path


@pytest.mark.parametrize("data", [
    {"mcp_servers": {"codegraph": CODEGRAPH}},
    {"nested": {"mcpServers": {"codegraph": CODEGRAPH}}},
    {"mcpServers": {"codegraph": {**CODEGRAPH, "enabled": False}}},
], ids=["pi-config-line-62-only-top-level-key", "pi-config-line-62-no-nested-forms",
        "pi-config-line-100-disabled-not-connected"])
def test_pi_loader_does_not_count_other_shapes_or_disabled(kit_registry, capsys, tmp_path, data):
    """Возврат 3 по #703: у загрузчика pi 1.7.0 серверы — только записи верхнеуровневого
    mcpServers файла (pi-mcp-config.js:62: Object.entries(parsed.mcpServers ?? {})); ключ
    mcp_servers и вложенные формы — не серверы. Запись с enabled:false остаётся в конфиге,
    но не подключается (pi-mcp-config.js:100-101) — в поле её нет."""
    _home_mcp_config({}, text=json.dumps(data))
    assert _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")[
        "mcp_servers_configured"] == []


@pytest.mark.parametrize("text", ["[1, 2]", '"mcp"', '{"mcpServers": 5}'],
                         ids=["file-array", "file-string", "mcpServers-not-object"])
def test_a_file_form_error_hides_its_servers(kit_registry, capsys, tmp_path, text):
    """Файл не объект или mcpServers не объект — ошибка файла: pi не загружает из него ни
    одного сервера (pi-mcp-config.js:54-57: errors.push + return), но состав известен —
    [], не None; ошибка одного файла другие не отменяет — проектный файл считается."""
    _home_mcp_config({}, text=text)
    assert _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")[
        "mcp_servers_configured"] == []
    _project_mcp_config(tmp_path, {"codegraph": CODEGRAPH})
    assert _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")[
        "mcp_servers_configured"] == ["codegraph"]


def test_a_project_override_can_disable_a_global_server(kit_registry, capsys, tmp_path, monkeypatch):
    """Проектный override без command меняет только enabled/exposure/toolExposure глобальной
    записи (pi-mcp-config.js:8-11, 63-77): enabled:false выключает сервер — в поле его нет;
    в review scrub_mcp сам override стирает (нет command) и глобальная запись остаётся."""
    _trusted_tools(monkeypatch)
    _home_mcp_config({"codegraph": CODEGRAPH})
    _project_mcp_config(tmp_path, {"codegraph": {"enabled": False}})
    assert _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")[
        "mcp_servers_configured"] == []
    assert _plan_with_code_kit(capsys, tmp_path)["mcp_servers_configured"] == ["codegraph"]


def test_a_project_override_without_command_keeps_the_global_entry(kit_registry, capsys, tmp_path, monkeypatch):
    """Override с exposure сервер не выключает — глобальная запись остаётся и грузится
    (pi-mcp-config.js:8-11); override на имя без глобальной базы pi отбрасывает
    (pi-mcp-config.js:67-69) — проектного имени в поле нет."""
    _trusted_tools(monkeypatch)
    _home_mcp_config({"codegraph": CODEGRAPH})
    _project_mcp_config(tmp_path, {"codegraph": {"exposure": "direct"}, "rea": {}})
    assert _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")[
        "mcp_servers_configured"] == []


def test_an_untrusted_project_hides_project_servers(kit_registry, capsys, tmp_path, monkeypatch):
    """Проектный файл читается только для доверенного проекта (pi-mcp-config.js:106):
    project_trusted=False — проектные имена не обещаются, домашние считаются. hw-run запускает
    pi с --approve (projectTrustOverride = true, pi cli/args.js:266; core/project-trust.js:19
    возвращает его сразу), поэтому в реальных запусках проект доверен всегда."""
    _trusted_tools(monkeypatch)
    _home_mcp_config({"serena": {"command": "uvx", "args": SERENA_ARGS}})
    workdir = tmp_path / "wt"
    _project_mcp_config(tmp_path, {"codegraph": CODEGRAPH})
    assert hw_run.configured_mcp_servers("pi", "implementation", workdir) == ["serena", "codegraph"]
    assert hw_run.configured_mcp_servers("pi", "implementation", workdir, project_trusted=False) == ["serena"]
    empty_home = tmp_path / "empty-home"  # отсутствующие файлы обоих уровней — известный пустой список
    (empty_home / ".pi" / "agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(empty_home))
    empty = tmp_path / "empty"
    empty.mkdir()
    assert hw_run.configured_mcp_servers("pi", "implementation", empty) == []


def test_the_same_name_in_both_files_counts_once(kit_registry, capsys, tmp_path, monkeypatch):
    """Проектная запись с тем же именем заменяет глобальную (pi-mcp-config.js:5-6), имя
    в поле один раз; заменённая запись тоже проходит проверку загрузчика."""
    _trusted_tools(monkeypatch)
    _home_mcp_config({"codegraph": CODEGRAPH})
    _project_mcp_config(tmp_path, {"codegraph": {"command": "codegraph"}})  # замена без args
    assert _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")[
        "mcp_servers_configured"] == ["codegraph"]


def test_an_entry_pi_rejects_is_not_counted(kit_registry, capsys, tmp_path, monkeypatch):
    """Запись без command/url загрузчик не возьмёт (pi-mcp config.js:49 needs either command
    or url) — в поле её нет, соседняя запись остаётся; конфликт имён, различающихся только
    «-» и «_» (pi-mcp naming.js mcpNamespace), тоже отбрасывает запись."""
    _trusted_tools(monkeypatch)
    _home_mcp_config({"broken": {}, "codegraph": CODEGRAPH})
    _project_mcp_config(tmp_path, {"code-graph": {"command": "codegraph"}})  # namespace codegraph занят
    assert _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")[
        "mcp_servers_configured"] == ["codegraph"]


# --- находки ревью Codex (#703): план и scrub_mcp разбирают файл одним строгим чтецом ------------


def test_an_inf_number_refuses_the_scrub_and_promises_nothing(kit_registry, capsys, tmp_path, monkeypatch):
    """Находка 1 (#703): 1e999 в соседнем поле json.loads питона даёт inf, scrub_mcp пишет
    вычищенный файл через json.dumps — токен Infinity, не JSON, pi отвергает файл целиком,
    а план обещал codegraph. Строгий чтец отвергает и такие числа: поле None в обоих режимах,
    scrub_mcp тот же файл отказывает.
    """
    _trusted_tools(monkeypatch)
    text = '{"demo":1e999,"mcpServers":{"codegraph":{"command":"codegraph","args":["serve","--mcp"]}}}'
    path = _home_mcp_config({}, text=text)
    impl = _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")
    assert impl["mcp_servers_configured"] is None
    assert _plan_with_code_kit(capsys, tmp_path)["mcp_servers_configured"] is None
    with pytest.raises(hw_run.HwRunError):
        hw_run.scrub_mcp(path, tmp_path / "scrubbed.json")


def test_a_bom_config_shows_unknown_servers(kit_registry, capsys, tmp_path, monkeypatch):
    """Находка 2 (#703): файл с UTF-8 BOM scrub_mcp не читает (запуск целиком отказывает),
    а поле снимало BOM и обещало серверы. Чтец один, как у scrub_mcp: BOM не снимается —
    поле None (отказ запуска — не известный пустой список) в обоих режимах.
    """
    _trusted_tools(monkeypatch)
    path = _home_mcp_config({"codegraph": CODEGRAPH})
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    impl = _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")
    assert impl["mcp_servers_configured"] is None
    assert _plan_with_code_kit(capsys, tmp_path)["mcp_servers_configured"] is None
    with pytest.raises(hw_run.HwRunError):
        hw_run.scrub_mcp(path, tmp_path / "scrubbed.json")


@pytest.mark.parametrize("text", [
    '{"mcpServers":{"codegraph":{"command":"codegraph","args":["serve","--mcp"]}},}',
    '{"mcpServers":{"codegraph":{"command":"codegraph","args":["serve","--mcp"]}}} // demo',
], ids=["trailing-comma", "comment"])
def test_a_jsonc_config_is_not_promised_in_implementation(kit_registry, capsys, tmp_path, monkeypatch, text):
    """Ревью r7 (#703): в implementation pi читает сам файл строгим JSON.parse — JSONC (хвостовая
    запятая, комментарий) он отвергает целиком; поле не обещает codegraph. В review scrub_mcp
    переписывает файл чистым JSON, там JSONC читается."""
    _trusted_tools(monkeypatch)
    _home_mcp_config({}, text=text)
    impl = _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")
    assert impl["mcp_servers_configured"] is None


def test_review_field_reads_newlines_like_scrub(kit_registry, capsys, tmp_path, monkeypatch):
    """Ревью r8 (#703): scrub_mcp читает файл read_text (\r -> \n), и пустая секция после
    `// ...\r` у него заменяет первую; поле читало байты и прятало её в комментарий.
    Поле в review читает переводы строк так же: codegraph не обещается, scrub_mcp пишет пусто."""
    _trusted_tools(monkeypatch)
    text = ('{"mcpServers":{"codegraph":{"command":"codegraph","args":["serve","--mcp"]}}'
            ' // demo\r,"mcpServers":{},\n}')
    path = _home_mcp_config({}, text=text)
    path.write_bytes(text.encode("utf-8"))
    assert _plan_with_code_kit(capsys, tmp_path)["mcp_servers_configured"] == []
    hw_run.scrub_mcp(path, tmp_path / "scrubbed.json")
    assert json.loads((tmp_path / "scrubbed.json").read_text()) == {"mcpServers": {}}


@pytest.mark.parametrize("spec", [
    {"command": "code\u0000graph", "args": ["serve", "--mcp"]},
    {"command": "codegraph", "args": ["serve\u0000", "--mcp"]},
], ids=["nul-in-command", "nul-in-args"])
def test_a_nul_record_is_not_promised(kit_registry, capsys, tmp_path, monkeypatch, spec):
    """Находка 3 (#703): command или аргумент с NUL — транспорт pi отвергнет такой argv,
    запись не обещается: поле [] в обоих режимах, план строится.
    """
    _trusted_tools(monkeypatch)
    _home_mcp_config({"codegraph": spec})
    impl = _plan_with_code_kit(capsys, tmp_path, "code", "--task-mode", "implementation")
    assert impl["mcp_servers_configured"] == []
    assert _plan_with_code_kit(capsys, tmp_path)["mcp_servers_configured"] == []


def test_a_no_mcp_flag_kit_announces_no_servers(kit_registry, capsys, tmp_path, monkeypatch):
    """Находка 4 (#703): признак «MCP отключён» — итоговый флаг программы (--no-mcp в argv),
    не секция mcp в таблице комплектов: комплект с --no-mcp без секции раньше давал None
    («всё настроенное»). Граница mcp_servers [] и поле [], даже когда конфиг машины настроен.
    """
    registry = Path(os.environ["HW_MODEL_REGISTRY"])
    table = yaml.safe_load(registry.read_text(encoding="utf-8"))
    table["hw_run_kits"]["quiet"] = {"programs": ["pi"], "flags": {"pi": ["--no-mcp"]}}
    registry.write_text(yaml.safe_dump(table, allow_unicode=True), encoding="utf-8")
    _trusted_tools(monkeypatch)
    _home_mcp_config({"codegraph": CODEGRAPH})
    plan = _plan_with_code_kit(capsys, tmp_path, "quiet")
    assert plan["mcp_servers"] == []
    assert plan["mcp_servers_configured"] == []


# --- школа добавляет свои скиллы поверх комплекта; дубли не возникают (#667) ---------------------


def test_matt_school_adds_tdd_and_implement_on_implementation(kit_registry, capsys, tmp_path):
    """Мэтт на правках добавляет к комплекту tdd и implement; tdd уже едет комплектом «код» —
    текст один раз, без дубля."""
    workdir = tmp_path / "wt-matt"
    workdir.mkdir()
    plan = _plan(capsys, "--agent", "glm-pi", "--school", "matt", "--task-mode", "implementation",
                 "--workdir", str(workdir), "--kit", "code", "--kit-reason", "правки кода", "TASK-TEXT")
    matt_id = hw_run.SCHOOLS["matt"]["skill"][1]
    assert plan["journal"]["skills"] == [matt_id, hw_run.TDD_SKILL_ID,
                                         hw_run.IMPLEMENT_SKILL_ID, hw_run.PONYTAIL_SKILL_ID]
    preamble = plan["preamble"]
    assert preamble.count(hw_run.TDD_SKILL.read_text(encoding="utf-8").strip()) == 1
    assert hw_run.IMPLEMENT_SKILL.read_text(encoding="utf-8").strip() in preamble
    assert plan["argv"].count("--skill") == 2  # файлы комплекта (ponytail, tdd) — по одному


def test_matt_school_adds_nothing_on_review(kit_registry, capsys):
    """Мэтт свои скиллы добавляет только на правках: в ревью состав комплекта без добавок."""
    plan = _plan(capsys, "--agent", "glm-pi", "--school", "matt", "--kit", "code",
                 "--kit-reason", "правки кода", "TASK-TEXT")
    matt_id = hw_run.SCHOOLS["matt"]["skill"][1]
    assert plan["journal"]["skills"] == [matt_id, hw_run.PONYTAIL_SKILL_ID, hw_run.TDD_SKILL_ID]
    assert hw_run.IMPLEMENT_SKILL.read_text(encoding="utf-8").strip() not in plan["preamble"]


def test_matt_school_skills_on_full_and_bare_without_duplicates(kit_registry, capsys, tmp_path):
    """На полном комплекте школа matt добавляет tdd и implement текстом, argv прежний;
    на голом — тот же состав без дублей, --skill только у скиллов комплекта."""
    workdir = tmp_path / "wt-matt-full"
    workdir.mkdir()
    bare_workdir = tmp_path / "wt-matt-bare"
    bare_workdir.mkdir()
    matt_id = hw_run.SCHOOLS["matt"]["skill"][1]
    expected = [matt_id, hw_run.TDD_SKILL_ID, hw_run.IMPLEMENT_SKILL_ID, hw_run.PONYTAIL_SKILL_ID]
    full = _plan(capsys, "--agent", "glm-pi", "--school", "matt", "--task-mode", "implementation",
                 "--workdir", str(workdir), "TASK-TEXT")
    assert full["journal"]["skills"] == expected
    assert not {"--skill", "--no-skills", "--exclude-tools"}.intersection(full["argv"])
    bare = _plan(capsys, "--agent", "glm-pi", "--school", "matt", "--task-mode", "implementation",
                 "--workdir", str(bare_workdir), "--kit", "bare", "--kit-reason", "механика", "TASK-TEXT")
    assert bare["journal"]["skills"] == expected
    assert bare["argv"].count("--skill") == 1  # файлом едет только ponytail (таблица bare)
    assert bare["preamble"].count(hw_run.TDD_SKILL.read_text(encoding="utf-8").strip()) == 1
