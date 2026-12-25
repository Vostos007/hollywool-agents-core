"""План запуска одним швом (#661): `task --plan-only --json` печатает то, что получит исполнитель
(argv, оверлей окружения, преамбула и её размер, поля журнала), ничего не запуская и не записывая;
обычный запуск собирает argv и преамбулу тем же планом. Без школы — ecc (#665). Офлайн: фейковые
CLI, синтетический ростер."""

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
from test_hw_run import _pi_says, agent_with, fake, plain_env, read  # noqa: E402, F401
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)

PROGRAMS = ("pi", "opencode2", "agy", "cursor-agent")
BYPASS = {
    "pi": {"--approve"},
    "opencode2": {"--auto"},
    "agy": {"--dangerously-skip-permissions"},
    "cursor-agent": {"--yolo", "--trust", "--approve-mcps"},
}
CONFINEMENT = {"opencode2": "full_access_bypass_flags"}  # остальные — review
# Школа по умолчанию — ecc (#665): ожидание строится из самого закреплённого файла, не из констант hw_run.
SKILL_FILE = Path(hw_run.__file__).resolve().parent / "skills" / "ecc-mode" / "SKILL.md"
SKILL_TEXT = SKILL_FILE.read_text(encoding="utf-8")
SKILL_ID = "ecc-mode@" + hashlib.sha256(SKILL_FILE.read_bytes()).hexdigest()[:7]


def _mode_flags(cli: str, workdir: Path) -> list[str]:
    """opencode2's plan here is implementation with its own folder; its review plan is pinned in
    test_hw_run_bwrap.py (owner 30.11: `--standalone` behind the sandbox)."""
    return ["--task-mode", "implementation", "--workdir", str(workdir)] if cli == "opencode2" else []


def _plan_only(cli: str, workdir: Path, capsys, *more: str) -> dict:
    assert hw_run.main(["task", "--agent", agent_with(cli), "--plan-only", "--json",
                        *_mode_flags(cli, workdir), *more]) == 0
    return json.loads(capsys.readouterr().out)


def _forbid_launch(monkeypatch):
    """Ни процесса, ни песочницы, ни квоты запуска, ни чистки записей: план их не касается."""
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("CLI started"))
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: pytest.fail("sandbox probed"))
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: pytest.fail("old jobs pruned"))
    monkeypatch.setattr(hw_run, "_busy_task_or_folder", lambda **k: pytest.fail("admission checked"))
    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda *a, **k: pytest.fail("launch quota checked"))
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda *a, **k: pytest.fail("launch quota checked"))


@pytest.mark.parametrize("cli", PROGRAMS)
def test_plan_only_prints_what_the_executor_gets_without_a_job_or_a_cli(
        plain_env, monkeypatch, tmp_path, capsys, cli):
    _forbid_launch(monkeypatch)
    workdir = tmp_path / "wt"
    workdir.mkdir()
    monkeypatch.chdir(workdir)  # без --workdir исполнитель работает в папке вызывающего
    plan = _plan_only(cli, workdir, capsys, "TASK-TEXT")
    assert plan["argv"][0] == cli
    # у правки (opencode2) к заданию едет граница ответа (владелец 24.12.2026)
    assert plan["argv"][-1].endswith(
        hw_run.worker_task_text("TASK-TEXT", "implementation" if cli == "opencode2" else "review"))
    assert BYPASS[cli] <= set(plan["argv"])
    assert plan["preamble"].startswith(f"ecc-mode skill, vendored as {SKILL_ID}:\n\n")
    assert SKILL_TEXT.strip() in plan["preamble"] and "ub-mode" not in plan["preamble"]
    assert plan["preamble"].rstrip().endswith("---")
    assert plan["preamble_bytes"] == len(plan["preamble"].encode("utf-8")) > 0
    assert plan["env_overlay"] == {}
    journal = plan["journal"]
    assert journal["agent"] == agent_with(cli) and journal["prompt"] == "TASK-TEXT"
    assert journal["school"] == journal["preset"] == "ecc" \
        and journal["skills"] == [SKILL_ID, hw_run.PONYTAIL_SKILL_ID]  # ponytail — в каждом комплекте
    assert journal["skill_delivery"] == "prompt_preamble"
    mode = "implementation" if cli == "opencode2" else "review"
    assert journal["task_mode"] == mode and journal["write"] is (cli == "opencode2")
    assert journal["confinement"] == journal["execution_contract"] == CONFINEMENT.get(cli, "bwrap_read_only")
    assert journal["workdir"] == str(workdir)
    assert not hw_run.jobs_root().exists()  # ни папки задания, ни корня записей


def test_plan_only_prints_json_with_or_without_the_flag(plain_env, capsys):
    seen = []
    for flags in (["--plan-only"], ["--plan-only", "--json"], ["--json", "--plan-only"]):
        assert hw_run.main(["task", "--agent", "glm-pi", *flags, "hi"]) == 0
        seen.append(json.loads(capsys.readouterr().out))
    assert [plan["argv"] for plan in seen[1:]] == [seen[0]["argv"]] * 2
    assert seen[0]["argv"][0] == "pi" and seen[0]["argv"][-1].endswith("hi")


@pytest.mark.parametrize("cli", PROGRAMS)
def test_plan_is_the_argv_and_preamble_the_launch_builds_today(plain_env, monkeypatch, tmp_path, capsys, cli):
    """Эталон — нынешняя сборка (argv_for и load_skill_preamble): план каждой программы совпадает с ней."""
    workdir = tmp_path / "wt"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    plan = _plan_only(cli, workdir, capsys, "--timeout", "60", "TASK-TEXT")
    roster_plan = hw_run.resolve_plan(agent_with(cli))
    preamble = hw_run._attach_runtime_context(
        hw_run.load_skill_preamble(cli), 60, hw_run.STALL_TIMEOUT_S
    )
    mode = "implementation" if cli == "opencode2" else "review"  # the mode _plan_only asked for
    argv = hw_run.argv_for(
        roster_plan, preamble + hw_run.worker_task_text("TASK-TEXT", mode), 60, workspace=workdir, task_mode=mode)
    assert plan["argv"] == argv
    assert plan["preamble"] == preamble
    assert plan["preamble_bytes"] == len(preamble.encode("utf-8"))
    assert plan["journal"]["workdir"] == str(workdir) and plan["journal"]["timeout_s"] == 60


def test_an_ordinary_launch_runs_the_planned_argv_and_writes_the_planned_journal(plain_env, tmp_path, capsys):
    """Тот же план: квитанция запуска — поля журнала плана, процессу ушла запланированная команда."""
    seen = tmp_path / "prompt.txt"
    fake(plain_env, "pi", f'for a in "$@"; do last="$a"; done\nprintf "%s" "$last" > {seen}\n' + _pi_says("ok"))
    flags = ["--agent", "glm-pi", "--timeout", "10", "--task-id", "T-1", "--owner", "claude:s1"]
    assert hw_run.main(["task", "--plan-only", "--json", *flags, "TASK-TEXT"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert hw_run.main(["task", "--json", *flags, "TASK-TEXT"]) == 0  # --json без --plan-only запускает
    out = json.loads(capsys.readouterr().out)
    job = Path(out["job_dir"])
    request = read(job, "request.json")
    # Проверка квоты запуска — не часть плана: её предупреждение (`limits: unavailable` без orca
    # в тесте) появляется только у запуска; остальные поля квитанции — поля журнала плана.
    assert request.pop("warnings") == ["limits: unavailable"]
    assert request == {key: value for key, value in plan["journal"].items() if key != "warnings"}
    assert plan["journal"]["warnings"] == []
    command = read(job, "command.json")["argv"]
    assert command[:-1] == plan["argv"][:-1]  # промпт в command.json заменён указанием на квитанцию
    assert seen.read_text(encoding="utf-8") == plan["argv"][-1]


def test_plan_carries_the_skill_warning_the_launch_records(plain_env, monkeypatch, capsys):
    monkeypatch.setattr(hw_run, "ECC_MODE_SKILL_SHA256", "0" * 64)
    assert hw_run.main(["task", "--agent", "glm-pi", "--plan-only", "--json", "hi"]) == 0
    captured = capsys.readouterr()
    plan = json.loads(captured.out)
    assert any("differs from the vendored copy" in w for w in plan["warnings"])
    assert plan["journal"]["warnings"] == plan["warnings"]
    assert captured.err == ""  # предупреждение только в плане


@pytest.mark.parametrize("vanished", [False, True])
def test_plan_without_workdir_never_creates_directories(plain_env, monkeypatch, tmp_path, capsys, vanished):
    if vanished:
        monkeypatch.setattr(Path, "cwd", classmethod(lambda cls: (_ for _ in ()).throw(OSError("gone"))))
    before = {str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*")}
    hw_run.main(["task", "--agent", "glm-pi", "--plan-only", "--json", "hello"])
    capsys.readouterr()
    assert {str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*")} == before


@pytest.mark.parametrize("case,expected", [("sandbox", "sandbox unavailable"), ("size", "is over")])
def test_launch_refusals_precede_missing_workdir(plain_env, monkeypatch, tmp_path, capsys, case, expected):
    def refuse():
        raise hw_run.HwRunError("sandbox unavailable")
    monkeypatch.setattr(hw_run, "require_sandbox", refuse)
    prompt = "x" * (hw_run.MAX_FINAL_PROMPT_BYTES + 1) if case == "size" else "hello"
    assert hw_run.main(["task", "--json", "--agent", "glm-pi", "--workdir", str(tmp_path / "missing"), prompt]) == 2
    assert expected in json.loads(capsys.readouterr().out)["reason"]


@pytest.mark.parametrize("case", ["size", "sandbox", "cwd"])
def test_deleted_cwd_relative_workdir_preserves_refusal_order_and_record(plain_env, monkeypatch, tmp_path, capsys, case):
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    def probe():
        if case == "sandbox":
            raise hw_run.HwRunError("sandbox unavailable")
        return ()
    monkeypatch.setattr(hw_run, "require_sandbox", probe)
    prompt = "x" * (hw_run.MAX_FINAL_PROMPT_BYTES + 1) if case == "size" else "hi"
    rc = hw_run.main(["task", "--json", "--agent", "glm-pi", "--workdir", "relative", prompt])
    out = json.loads(capsys.readouterr().out)
    if case == "cwd":
        assert rc == 1 and out["reason"] == "launch_error"
        assert read(Path(out["job_dir"]), "result.json")["reason"] == "launch_error"
    else:
        assert rc == 2 and {"size": "is over", "sandbox": "sandbox unavailable"}[case] in out["reason"]
        assert not hw_run.jobs_root().exists()


def test_cwd_disappears_during_sandbox_probe_uses_one_workspace(plain_env, monkeypatch, tmp_path, capsys):
    original = tmp_path / "original"
    original.mkdir()
    monkeypatch.chdir(original)
    def probe():
        original.rmdir()
        return ()
    monkeypatch.setattr(hw_run, "require_sandbox", probe)
    seen = tmp_path / "seen"
    fake(plain_env, "cursor-agent", f'printf "%s\\n" "$PWD" "$@" > {seen}\n' +
         'echo \'{"type":"result","result":"ok","model":"grok-4.7-high"}\'')
    hw_run.main(["task", "--json", "--agent", agent_with("cursor-agent"), "hi"])
    out = json.loads(capsys.readouterr().out)
    workspace = str(hw_run.jobs_root() / "_workspace")
    assert read(Path(out["job_dir"]), "request.json")["workdir"] == workspace
    args = seen.read_text().splitlines()
    assert args[0] == workspace and args[args.index("--workspace") + 1] == workspace


@pytest.mark.parametrize("case", ["size", "sandbox"])
def test_skill_warning_is_printed_before_early_refusal(plain_env, monkeypatch, capsys, case):
    """Предупреждение скилла печатает _prepare_launch; отказ песочницы идёт после него, отказ размера — в нём."""
    monkeypatch.setattr(hw_run, "ECC_MODE_SKILL_SHA256", "0" * 64)  # школа по умолчанию — ecc (#665)

    def refuse():
        raise hw_run.HwRunError("sandbox unavailable")

    monkeypatch.setattr(hw_run, "require_sandbox", refuse)
    prompt = "x" * (hw_run.MAX_FINAL_PROMPT_BYTES + 1) if case == "size" else "hi"
    assert hw_run.main(["task", "--json", "--agent", "glm-pi", prompt]) == 2
    captured = capsys.readouterr()
    assert "differs from the vendored copy" in captured.err
    assert ("is over" if case == "size" else "sandbox unavailable") in json.loads(captured.out)["reason"]


@pytest.mark.parametrize("flag,value", [
    ("--timeout", "nan"), ("--timeout", "inf"), ("--timeout", "-1"),
    ("--stall-timeout", "nan"), ("--stall-timeout", "inf"), ("--stall-timeout", "-1"),
    ("--start-timeout", "nan"), ("--start-timeout", "inf"), ("--start-timeout", "-1"),
])
def test_non_finite_timeouts_are_refused_before_plan_or_argv(plain_env, monkeypatch, capsys, flag, value):
    """nan/inf/отрицательные сроки — код 2 до plan_launch и сборки argv (agy print-timeout)."""
    _forbid_launch(monkeypatch)
    assert hw_run.main(["task", "--plan-only", "--json", "--agent", "glm-pi", flag, value, "hi"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "refused" and "≥ 0" in out["reason"]


def test_agy_nan_timeout_never_reaches_argv_or_internal_error(plain_env, monkeypatch, capsys, tmp_path):
    """До сборки agy print-timeout: nan — отказ 2, не internal_error 1."""
    _forbid_launch(monkeypatch)
    rc = hw_run.main(["task", "--json", "--agent", agent_with("agy"),
                      "--workdir", str(tmp_path / "absent"), "--timeout", "nan", "hi"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["status"] == "refused" and "--timeout" in out["reason"]


def test_plan_only_json_rejects_nan_timeout_with_strict_refusal(plain_env, monkeypatch, capsys):
    _forbid_launch(monkeypatch)
    assert hw_run.main(["task", "--plan-only", "--json", "--agent", "glm-pi", "--timeout", "nan", "hi"]) == 2
    raw = capsys.readouterr().out
    out = json.loads(raw)  # строгий JSON: NaN в journal.timeout_s недопустим
    assert out["status"] == "refused" and "--timeout" in out["reason"]


def test_stall_timeout_zero_still_allowed(plain_env, monkeypatch, capsys):
    _forbid_launch(monkeypatch)
    assert hw_run.main(["task", "--plan-only", "--json", "--agent", "glm-pi", "--stall-timeout", "0", "hi"]) == 0
    assert json.loads(capsys.readouterr().out)["journal"]["stall_timeout_s"] == 0


PROMPT_WITH_NUL = "before\x00after"


@pytest.mark.parametrize("flags", [["--plan-only", "--json"], ["--json"]])
def test_nul_in_prompt_refused_alike_in_plan_and_launch(plain_env, monkeypatch, capsys, flags):
    """NUL в промпте: отказ 2 до запуска и без папки задания; план и запуск ведут себя одинаково."""
    _forbid_launch(monkeypatch)
    rc = hw_run.main(["task", "--agent", agent_with("agy"), *flags, PROMPT_WITH_NUL])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["status"] == "refused" and "NUL" in out["reason"]
    assert not hw_run.jobs_root().exists()


def test_task_json_prints_when_agy_session_id_is_non_finite(plain_env, capsys):
    """Строгий JSON только у --plan-only: итог задания с session_id=inf печатается, stdout не пуст."""
    fake(plain_env, "agy", """echo '{"status":"SUCCESS","response":"ok","conversation_id":1e400}'\n""")
    rc = hw_run.main(["task", "--json", "--agent", agent_with("agy"), "hi"])
    raw = capsys.readouterr().out
    assert raw.strip(), "stdout must not be empty after task --json"
    out = json.loads(raw)
    assert rc in (0, 1) and out.get("session_id") == float("inf")


def test_plan_shows_default_high_effort_source_and_reason(plain_env, capsys):
    """#664: план показывает high по умолчанию; max только явно — без причины даёт
    предупреждение, с --effort-reason причина пишется в журнал плана."""
    assert hw_run.main(["task", "--agent", "glm-pi", "--plan-only", "--json", "hi"]) == 0
    default_plan = json.loads(capsys.readouterr().out)
    journal = default_plan["journal"]
    assert journal["requested_effort"] == "high" and journal["effort_source"] == "default"
    assert journal["effort_reason"] is None
    assert default_plan["argv"][default_plan["argv"].index("--thinking") + 1] == "high"
    assert hw_run.main(["task", "--agent", "glm-pi", "--plan-only", "--json",
                        "--effort", "max", "hi"]) == 0
    max_plan = json.loads(capsys.readouterr().out)
    assert max_plan["journal"]["requested_effort"] == "max"
    assert max_plan["journal"]["effort_source"] == "explicit"
    assert max_plan["journal"]["effort_reason"] is None
    assert any("max без причины" in w for w in max_plan["warnings"])
    assert hw_run.main(["task", "--agent", "glm-pi", "--plan-only", "--json",
                        "--effort", "max", "--effort-reason", "жёсткая задача T-1", "hi"]) == 0
    reasoned = json.loads(capsys.readouterr().out)
    assert reasoned["journal"]["effort_reason"] == "жёсткая задача T-1"
    assert reasoned["warnings"] == []


@pytest.mark.parametrize("cli", PROGRAMS)
def test_plan_carries_the_static_context_sources(plain_env, monkeypatch, tmp_path, capsys, cli):
    """#664: для замера стартового контекста план несёт список контекстных источников,
    которые программа загрузит на старте, — насколько это известно статически."""
    _forbid_launch(monkeypatch)
    workdir = tmp_path / "wt"
    workdir.mkdir()
    plan = _plan_only(cli, workdir, capsys, "TASK-TEXT")
    sources = plan["context_sources"]
    assert isinstance(sources, list) and sources and sources == hw_run.CONTEXT_SOURCES[cli]


def test_plan_only_refuses_what_a_launch_refuses_and_writes_nothing(plain_env, monkeypatch, capsys, tmp_path):
    _forbid_launch(monkeypatch)
    refused = [
        (["--agent", "glm-pi", "--task-mode", "implementation", "hi"], "explicit --workdir"),
        (["--agent", "glm-pi", "--school", "bogus", "hi"], None),  # {"error": "неизвестная школа"}
        (["--agent", "glm-pi", "--preset", "bogus", "hi"], None),  # --preset — псевдоним: тот же отказ
        (["--agent", "glm-pi", "--workdir", str(tmp_path / "absent"), "hi"], "workdir is not a folder"),
    ]
    room = hw_run.MAX_FINAL_PROMPT_BYTES - len(hw_run.load_skill_preamble("pi").encode("utf-8"))
    refused.append((["--agent", "glm-pi", "x" * (room + 1)], "is over"))
    for flags, reason in refused:
        capsys.readouterr()
        assert hw_run.main(["task", "--plan-only", "--json", *flags]) == 2, flags[:2]
        out = json.loads(capsys.readouterr().out)
        if reason is None:
            assert out == {"error": "неизвестная школа", "known": ["ecc", "matt", "poteto", "ub"]}
        else:
            assert out["status"] == "refused" and reason in out["reason"], out
    assert not hw_run.jobs_root().exists()
    # opencode2 review is a plan like the others (owner 30.11): a private server behind the sandbox;
    # the agent carries the reviewer role (zen-deepseek, the first opencode2 entry, is worker-only)
    assert hw_run.main(["task", "--plan-only", "--json", "--agent", "glm-5.3", "hi"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["argv"][2] == "--standalone" and plan["journal"]["confinement"] == "bwrap_read_only"
    assert plan["journal"]["task_mode"] == "review" and not hw_run.jobs_root().exists()


def test_review_launch_journal_records_roster_default_effort_not_explicit(tmp_path, monkeypatch):
    """agy и gemini-4-neon без --effort: effort_source default в журнале plan_launch."""
    monkeypatch.setenv("HW_RUN_ROSTER", str(hw_run.REPO_ROOT / "roster.yaml"))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(hw_run.REPO_ROOT / "models.yaml"))
    for agent in ("agy", "gemini-4-neon"):
        plan = hw_run.resolve_plan(agent, task_mode="review")
        assert plan["effort_source"] == "default"
        launch = hw_run.plan_launch(
            plan, "TASK", school="ecc", task_mode="review", task_type="review", workdir=tmp_path)
        assert launch["journal"]["effort_source"] == "default"
        assert launch["journal"]["effort_named"] is None


def test_plan_and_launch_journal_carry_the_work_kind(plain_env, tmp_path, capsys):
    """Вид работы (#662) — поле журнала плана: --kind и выведенный из типа вид видны в плане и в квитанции."""
    fake(plain_env, "pi", _pi_says("ok"))
    base = ["--agent", "glm-pi", "--timeout", "10"]
    assert hw_run.main(["task", "--plan-only", "--json", *base, "--kind", "docs", "TASK-TEXT"]) == 0
    assert json.loads(capsys.readouterr().out)["journal"]["work_kind"] == "docs"
    assert hw_run.main(["task", "--json", *base, "--kind", "docs", "TASK-TEXT"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert read(Path(out["job_dir"]), "request.json")["work_kind"] == "docs"


def test_plan_resolves_symlinked_workdir(plain_env, tmp_path, capsys):
    """Симлинк в пути задания (#741): песочница биндит разрешённые папки по реальным путям,
    исполнитель получает тоже реальный путь — иначе codex умирал с "No such file or directory"
    до чтения промпта (exit_nonzero)."""
    real = tmp_path / "real-repo"
    real.mkdir()
    link = tmp_path / "link-repo"
    link.symlink_to(real)
    assert hw_run.main(["task", "--plan-only", "--json", "--agent", agent_with("pi"),
                        "--workdir", str(link), "TASK-TEXT"]) == 0
    assert json.loads(capsys.readouterr().out)["journal"]["workdir"] == str(real)


@pytest.mark.parametrize("extra", [["--plan-only"], ["--write"]])
def test_workdir_refusal_checks_the_path_as_given_not_after_dotdot_collapse(plain_env, monkeypatch, tmp_path, capsys, extra):
    """Ревью #741 (блокирующая): отказ «workdir is not a folder» проверяется на пути от
    пользователя, до резолвинга. Несуществующий «…/stale/..» resolve() схлопывает в
    существующего родителя — prev-rev отдавал родительскую папку как рабочую (--write и план).
    Существующая папка с '..' в пути резолвится в реальный путь, как раньше."""
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("CLI started"))
    base = tmp_path / "base"
    base.mkdir()
    (base / "stale").mkdir()
    (base / "stale").rmdir()  # удалённый worktree: папка «есть» только после схлопывания '..'
    argv = ["task", "--json", "--agent", agent_with("pi"), *extra,
            "--workdir", str(base / "stale" / ".."), "TASK-TEXT"]
    assert hw_run.main(argv) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "refused" and "workdir is not a folder" in out["reason"]
    (base / "real").mkdir()  # существующая папка с '..': прежний контракт — реальный путь
    assert hw_run.main(["task", "--plan-only", "--json", "--agent", agent_with("pi"),
                        "--workdir", str(base / "real" / ".."), "TASK-TEXT"]) == 0
    assert json.loads(capsys.readouterr().out)["journal"]["workdir"] == str(base)


@pytest.mark.parametrize("created", ["during", "after"])
def test_workdir_race_never_plans_a_folder_the_single_resolution_did_not_check(
        plain_env, monkeypatch, tmp_path, capsys, created):
    """Ревью #741 (круг 3, блокирующая): resolve() вычислялся до проверки исходного пути, и
    «stale → repo/sub», созданный параллельной подготовкой worktree между вызовами, пропускал
    проверку («stale/..» уже существует), а план получал ранее вычисленный родителя. Резолюция
    одна и строгая: симлинк, созданный во время резолюции, делает «stale/..» равным repo — в
    плане repo и только repo; симлинк после резолюции — отказ, а не чужая папка. Прежний код
    с порядком «после» отдавал родителя tmp_path со статусом 0."""
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("CLI started"))
    (tmp_path / "repo" / "sub").mkdir(parents=True)
    stale, requested = tmp_path / "stale", tmp_path / "stale" / ".."
    real_resolve = Path.resolve

    def racing(self, *args, **kwargs):
        link = self == requested and not stale.exists()
        if link and created == "during":
            stale.symlink_to(tmp_path / "repo" / "sub")  # создан до прохода резолвера по компоненту
        value = real_resolve(self, *args, **kwargs)
        if link and created == "after":
            stale.symlink_to(tmp_path / "repo" / "sub")  # порядок ревью: после вычисления резолюции
        return value

    monkeypatch.setattr(Path, "resolve", racing)
    rc = hw_run.main(["task", "--plan-only", "--json", "--agent", agent_with("pi"),
                      "--workdir", str(requested), "TASK-TEXT"])
    out = json.loads(capsys.readouterr().out)
    if created == "during":
        # путь в момент резолюции означает repo — план несёт repo, не родителя tmp_path
        assert rc == 0 and out["journal"]["workdir"] == str(tmp_path / "repo")
    else:
        # на момент строгой резолюции пути ещё нет — отказ, а не ранее вычисленный родитель
        assert rc == 2 and out["status"] == "refused" and "workdir is not a folder" in out["reason"]
        assert "journal" not in out


def test_plan_runs_the_mount_check_the_launch_runs(plain_env, tmp_path, monkeypatch, capsys):
    """План и запуск согласованы (#755, остаток #741): --plan-only гонит ту же проверку
    refuse_unsafe_workdir (монтажную), что запуск в bwrap_prefix. Кодекс-факт PR #751:
    план принимал путь сквозь симлинк и «..», чей вычисленный каталог содержит HOME,
    а запуск ту же папку отказывал. В режиме правки (write) запуск песочницы и
    монтажной проверки не ведёт — план тоже не отказывает."""
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("CLI started"))
    repo = tmp_path / "repo"
    (repo / "home").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(repo / "home"))  # подменённый HOME внутри вычисленной папки
    link = tmp_path / "link"
    link.symlink_to(repo)
    argv = ["task", "--plan-only", "--json", "--agent", agent_with("pi"), "TASK-TEXT"]
    rc = hw_run.main([*argv, "--workdir", str(link / "..")])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["status"] == "refused"
    assert "review refused (confinement: refused)" in out["reason"]
    assert "is or contains the home folder" in out["reason"]
    # режим правки: запуск монтажную проверку не ведёт — план согласованно пропускает
    write_argv = [*argv, "--task-mode", "implementation", "--workdir", str(link / "..")]
    assert hw_run.main(write_argv) == 0
    assert json.loads(capsys.readouterr().out)["journal"]["workdir"] == str(tmp_path)
