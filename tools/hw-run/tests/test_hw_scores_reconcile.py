"""Тесты свёртки вердиктов с merged PR (аудит П6): hw-run score --reconcile.

Вердикт — независимый факт «PR ветки слит в main», а не самооценка процесса: accept —
последнему заданию ветки, чей коммит в слитом PR; return — более ранним кругам; всё
остальное (PR открыт, закрыт без слияния, PR нет, коммита нет в PR, ошибка gh, бюджет,
агент не коммитил) — без записи, с причиной. Хранилище, задания, репозиторий и общий
бюджет gh — во временных каталогах; gh — фейк.
"""

import json
import os
import shutil
import sys
import textwrap
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402

NOW = 1_800_000_000.0  # фиксированное «сейчас»: окно не плывёт
URL = "https://example.com/org/repo.git"
OTHER_URL = "https://example.com/org/other.git"
GH_FIELDS = "number,state,createdAt,mergedAt,commits,baseRefName"

ROSTER = textwrap.dedent(
    """
    models:
      - id: cheap-agent
        can: [worker]
        cost: cheap
        priority: {worker: 1}
        hw_run:
          cli: pi
          provider: zai
          default_model: cheap-model
          models:
            cheap-model:
              efforts: {high: high, max: max}
              default_effort: high
      - id: good-agent
        can: [worker]
        cost: cheap
        priority: {worker: 3}
        hw_run:
          cli: pi
          provider: zai
          default_model: good-model
          models:
            good-model:
              efforts: {high: high}
              default_effort: high
    scoring:
      min_samples: 2
      threshold: 0.7
      half_life_days: 14
      ladder:
        code: [cheap-model, good-model]
    """
)


def synthetic_registry(path: Path) -> Path:
    """Канонический реестр ровно из моделей вымышленного roster."""
    import yaml

    lines = ["models:"]
    for entry in yaml.safe_load(ROSTER)["models"]:
        for key, spec in ((entry.get("hw_run") or {}).get("models") or {}).items():
            lines += [f"  {key}:", "    runtimes: [pi]"]
            for token in ((spec or {}).get("efforts") or {}).values():
                lines += [f"  {token}:", "    runtimes: [pi]"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Временные roster/реестр/задания/хранилище; общий бюджет gh — тоже временный
    (иначе тест тратил бы единицы живого общего счётчика хоста)."""
    roster = tmp_path / "roster.yaml"
    roster.write_text(ROSTER, encoding="utf-8")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(synthetic_registry(tmp_path / "models.yaml")))
    monkeypatch.setenv("HW_RUN_JOBS", str(jobs))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HW_GH_BUDGET_STATE", str(tmp_path / "gh-budget.json"))
    monkeypatch.delenv("HW_CI_GH_BUDGET", raising=False)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return {"jobs": jobs, "tmp": tmp_path, "bin": bin_dir}


def write_origin(path: Path, url: str = URL) -> None:
    """Каталог с .git/config и remote origin — как рабочая копия (git не запускается)."""
    (path / ".git").mkdir(parents=True)
    (path / ".git" / "config").write_text(f'[remote "origin"]\n\turl = {url}\n', encoding="utf-8")


def make_job(root: Path, seq: int, workdir: str, *, branch=None, head_start=None, head_end=None,
             task_id=None, mode="implementation", agent="cheap-agent", model="cheap-model",
             status="ok", clock: float = NOW) -> str:
    """Папка задания с квитанциями, годными для ключа вердикта; время — clock назад по seq
    (меньше seq — позже). CLI-тесты дают настоящее время: команда считает окно от time.time()."""
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(clock - seq * 3600))
    job_id = f"job-{stamp}-{seq:06d}"
    folder = root / job_id
    folder.mkdir()
    common = {"agent": agent, "model_key": model, "requested_model": None,
              "resolved_model_id": model, "effort": "high", "task_type": "code"}
    result = {
        **common, "job_id": job_id, "mode": mode, "status": status, "rc": 0, "effort_match": None,
        "elapsed_s": 600, "workdir": workdir, "branch": branch,
        "head_start": head_start, "head_end": head_end,
    }
    request = {**common, "task_mode": mode, "workdir": workdir}
    for data in (result, request):
        if task_id is not None:
            data["task_id"] = task_id
    (folder / "result.json").write_text(json.dumps(result), encoding="utf-8")
    (folder / "request.json").write_text(json.dumps(request), encoding="utf-8")
    return job_id


def clean_end(job_folder: Path) -> None:
    """Снимок git status на конце задания-правки (check.dirty итога объявленной проверки, круг 4б
    #663): копия чистая — как у завершённого ok задания с зелёной проверкой."""
    path = job_folder / "result.json"
    result = json.loads(path.read_text(encoding="utf-8"))
    result["check"] = {"status": "green", "dirty": False}
    path.write_text(json.dumps(result), encoding="utf-8")


def seed_run(job_id: str, seq: int, *, agent="cheap-agent", model="cheap-model",
             repo="repo", task_id: str | None = None) -> None:
    """Запись kind: run, как её оставляет hw-run после задания (тип задачи и имя репо)."""
    record = {
        "ts": NOW - seq * 3600, "kind": "run", "job_id": job_id, "repo": repo, "agent": agent,
        "model": model, "effort": "high", "task_type": "code", "status": "ok", "rc": 0,
        "elapsed_s": 600,
    }
    if task_id is not None:
        record["task_id"] = task_id
    hw_scores.append_record(record)


def store_records() -> list[dict]:
    path = hw_scores.scores_path()
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def verdicts() -> list[dict]:
    return [r for r in store_records() if r.get("kind") == "verdict"]


def pr(state: str, *oids: str, number: int = 1, base: str = "main") -> dict:
    merged = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 3600)) if state == "MERGED" else None
    created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 24 * 3600))
    return {"number": number, "state": state, "createdAt": created, "mergedAt": merged, "baseRefName": base,
            "commits": [{"oid": oid} for oid in oids]}


class FakeGh:
    """Один вызов на (репозиторий, ветка): список PR ветки из словаря; fail — ошибка gh."""

    def __init__(self, prs_by_branch: dict, fail: bool = False):
        self.prs, self.fail, self.calls = prs_by_branch, fail, []

    def __call__(self, repo: str, branch: str) -> list[dict]:
        self.calls.append((repo, branch))
        if self.fail:
            raise RuntimeError("gh exit 1")
        return self.prs.get(branch, [])


class FakeBudget:
    """Общий почасовой бюджет: take() — дали единицу или нет."""

    def __init__(self, allows: bool = True):
        self.allows, self.calls = allows, 0

    def take(self, max_wait) -> bool:
        assert max_wait is None  # разовый запрос: без ожидания и сна
        self.calls += 1
        return self.allows


class FakeClock:
    """Часы для hw_scores: monotonic стоит на заданном значении, пока тест не сдвинет его;
    остальное (sleep, strftime и прочее) — настоящий модуль time. Бюджет свёртки становится
    управляемым: исход не зависит от скорости машины (#704 п.3, #680 п.1)."""

    def __init__(self, start: float):
        self.now, self._real = start, time

    def monotonic(self) -> float:
        return self.now

    def advance_to(self, value: float) -> None:
        self.now = value

    def __getattr__(self, name):
        return getattr(self._real, name)


def at(url: str = URL) -> callable:
    return lambda workdir: (url, "workdir")


def reconcile(env, gh, *, gh_limit=40, budget=None, dry_run=False, origin=None) -> dict:
    jobs = hw_scores.collect_job_results(root=env["jobs"], days=14, now=NOW)
    return hw_scores.reconcile_verdicts(
        jobs, hw_scores.read_records(), gh_runner=gh, origin_of=origin or at(),
        budget=budget, gh_limit=gh_limit, dry_run=dry_run)


def rows_by_job(summary: dict) -> dict:
    return {row["job_id"]: row for row in summary["jobs"]}


# --- решение по группе: accept последнему, return более ранним ------------------------------------


def test_incomplete_task_group_after_prune_skips_reconcile(env):
    """Часть заданий группы снята prune: свёртка пропускает группу с причиной incomplete_group."""
    wt = env["tmp"] / "wt-prune"
    write_origin(wt)
    first = make_job(env["jobs"], 5, str(wt), branch="feat/prune", head_start="c0", head_end="c1", task_id="task-prune")
    second = make_job(env["jobs"], 2, str(wt), branch="feat/prune", head_start="c1", head_end="c2", task_id="task-prune")
    seed_run(first, 5, task_id="task-prune")
    seed_run(second, 2, task_id="task-prune")
    shutil.rmtree(env["jobs"] / first)
    gh = FakeGh({"feat/prune": [pr("MERGED", "c0", "c1", "c2")]})
    summary = reconcile(env, gh)
    assert gh.calls == [] and summary["reasons"].get("incomplete_group") == 1
    assert rows_by_job(summary)[second]["reason"] == "incomplete_group"
    assert verdicts() == []


def test_merged_pr_accepts_last_round_and_returns_earlier(env):
    """Слитый PR с коммитами обоих кругов: последний круг — accept, ранний — return; обе
    записи через путь cmd_score (ключ из квитанций), разные источники, одна цепочка task_id."""
    wt = env["tmp"] / "wt-a"
    write_origin(wt)
    first = make_job(env["jobs"], 5, str(wt), branch="feat/a", head_start="c0", head_end="c1",
                     task_id="task-a", agent="good-agent", model="good-model")
    second = make_job(env["jobs"], 2, str(wt), branch="feat/a", head_start="c1", head_end="c2",
                      task_id="task-a")
    seed_run(first, 5, agent="good-agent", model="good-model")
    seed_run(second, 2)
    gh = FakeGh({"feat/a": [pr("MERGED", "c0", "c1", "c2", number=12)]})
    summary = reconcile(env, gh)
    assert gh.calls == [(URL, "feat/a")]  # одна группа — один вызов
    rows = rows_by_job(summary)
    assert (rows[first]["verdict"], rows[first]["reason"]) == ("return", None)
    assert (rows[second]["verdict"], rows[second]["reason"]) == ("accept", None)
    assert rows[second]["pr"] == 12
    written = {v["job_id"]: v for v in verdicts()}
    assert set(written) == {first, second}
    assert written[first]["verdict"] == "return" and written[first]["agent"] == "good-agent"
    assert written[second]["verdict"] == "accept" and written[second]["agent"] == "cheap-agent"
    assert written[first]["source"] == "pr_sequence"
    assert written[second]["source"] == "pr_merge"
    assert all(v["chain"] == "task-a" for v in written.values())
    assert all(v["task_type"] == "code" and v["owner"] is None for v in written.values())
    assert summary["reasons"] == {"accept": 1, "return": 1}
    assert summary["written"] == {"accept": 1, "return": 1} and summary["confirmed"] == 2
    raw = hw_scores.scores_path().read_text(encoding="utf-8")
    assert "task-a" in raw and "feat/a" not in raw  # цепочка — task_id, не ветка
    assert "prompt" not in raw and "answer" not in raw  # только ключ задания, не тексты


def test_reused_branch_has_independent_pr_accepts(env):
    wt = env["tmp"] / "reused"
    write_origin(wt)
    first = make_job(env["jobs"], 5, str(wt), branch="feat/reused", head_start="a0", head_end="a1", task_id="a")
    second = make_job(env["jobs"], 2, str(wt), branch="feat/reused", head_start="b0", head_end="b1", task_id="b")
    rows = rows_by_job(reconcile(env, FakeGh({"feat/reused": [
        pr("MERGED", "a0", "a1", number=1), pr("MERGED", "b0", "b1", number=2),
    ]})))
    assert [(rows[job]["verdict"], rows[job]["pr"]) for job in (first, second)] == [("accept", 1), ("accept", 2)]
    assert {v["chain"] for v in verdicts()} == {"a", "b"}


def test_different_tasks_on_same_pr_each_accept(env):
    wt = env["tmp"] / "same-pr"
    write_origin(wt)
    first = make_job(env["jobs"], 5, str(wt), branch="feat/shared", head_start="a0", head_end="a1", task_id="a")
    second = make_job(env["jobs"], 2, str(wt), branch="feat/shared", head_start="a1", head_end="a2", task_id="b")
    rows = rows_by_job(reconcile(env, FakeGh({"feat/shared": [pr("MERGED", "a0", "a1", "a2")]})))
    assert [rows[job]["verdict"] for job in (first, second)] == ["accept", "accept"]
    assert {v["chain"] for v in verdicts()} == {"a", "b"}


def test_ambiguous_time_window_never_creates_return(env):
    wt = env["tmp"] / "ambiguous"
    write_origin(wt)
    gone = make_job(env["jobs"], 5, str(wt), branch="feat/ambiguous", head_start="a0", head_end="lost", task_id="a")
    make_job(env["jobs"], 2, str(wt), branch="feat/ambiguous", head_start="lost", head_end="a1", task_id="a")
    prs = [pr("MERGED", "a0", "a1", number=1), pr("MERGED", "b0", "b1", number=2)]
    rows = rows_by_job(reconcile(env, FakeGh({"feat/ambiguous": prs})))
    assert rows[gone]["verdict"] is None


def test_no_task_id_cannot_imply_a_return(env):
    wt = env["tmp"] / "missing-task"
    write_origin(wt)
    first = make_job(env["jobs"], 5, str(wt), branch="feat/no-task", head_start="a0", head_end="a1")
    second = make_job(env["jobs"], 2, str(wt), branch="feat/no-task", head_start="a1", head_end="a2")
    rows = rows_by_job(reconcile(env, FakeGh({"feat/no-task": [pr("MERGED", "a0", "a1", "a2")]})))
    assert [rows[job]["verdict"] for job in (first, second)] == ["accept", "accept"]


def test_time_budget_preserves_successful_groups(env, monkeypatch):
    """Бюджет не отменяет уже решённые группы: быстрая уложилась и записана, медленная —
    budget_time. Часы hw_scores подменены: стоят, пока идёт быстрый вызов, и перескакивают
    за дедлайн в момент вызова медленной ветки — верно независимо от скорости машины;
    подпроцесс не успевает съесть бюджет, потому что бюджет теперь не по настоящим часам
    (#704 п.3, #680 п.1)."""
    wt = env["tmp"] / "partial"
    write_origin(wt)
    accepted = make_job(env["jobs"], 1, str(wt), branch="fast", head_start="c0", head_end="c1", task_id="a")
    make_job(env["jobs"], 2, str(wt), branch="slow", head_start="c0", head_end="c1")
    gh = env["bin"] / "gh"
    response = json.dumps([pr("MERGED", "c0", "c1")])
    gh.write_text(f"#!/usr/bin/python3\nimport sys\nprint({response!r})\n", encoding="utf-8")
    gh.chmod(0o755)
    start, budget = 1000.0, 0.3
    clock = FakeClock(start)

    seen: dict = {}

    def runner(repo: str, branch: str):
        if branch != "slow":
            return hw_scores.default_pr_runner(repo, branch)  # модульный таймаут — сетка от зависания
        seen["scores_before_slow"] = hw_scores.scores_path().exists()
        clock.advance_to(start + budget + 1.0)  # медленный вызов съел остаток бюджета
        return None  # ответ не важен: часы за дедлайном — вызывающий ставит budget_time

    monkeypatch.setattr(hw_scores, "time", clock)
    jobs = hw_scores.collect_job_results(root=env["jobs"], days=14, now=NOW)
    summary = hw_scores.reconcile_verdicts(jobs, [], gh_runner=runner,
                                           origin_of=at(), time_budget_s=budget)
    assert seen.get("scores_before_slow") is True  # завершённая группа записана до следующего вызова gh
    assert rows_by_job(summary)[accepted]["verdict"] == "accept"
    assert summary["reasons"] == {"accept": 1, "budget_time": 1}
    assert [v["job_id"] for v in verdicts()] == [accepted]


def test_reconcile_time_budget_stops_hanging_gh(env):
    wt = env["tmp"] / "slow"
    write_origin(wt)
    for seq in range(1, 4):
        make_job(env["jobs"], seq, str(wt), branch=f"slow-{seq}", head_start="c0", head_end="c1")
    gh = env["bin"] / "gh"
    gh.write_text("#!/usr/bin/python3\nimport time\ntime.sleep(5)\n", encoding="utf-8")
    gh.chmod(0o755)
    jobs = hw_scores.collect_job_results(root=env["jobs"], days=14, now=NOW)
    started = time.monotonic()
    summary = hw_scores.reconcile_verdicts(jobs, [], gh_runner=hw_scores.default_pr_runner,
                                          origin_of=at(), time_budget_s=0.3)
    assert time.monotonic() - started < 2
    assert summary["reasons"]["budget_time"] >= 2
    assert verdicts() == []


def test_chain_falls_back_to_branch_without_task_id(env):
    wt = env["tmp"] / "wt-chain"
    write_origin(wt)
    make_job(env["jobs"], 3, str(wt), branch="feat/b", head_start="c0", head_end="c1")
    reconcile(env, FakeGh({"feat/b": [pr("MERGED", "c0", "c1")]}))
    assert [(v["verdict"], v["chain"]) for v in verdicts()] == [("accept", "feat/b")]


def test_three_rounds_one_call_and_one_accept(env):
    wt = env["tmp"] / "wt-3"
    write_origin(wt)
    ids = [make_job(env["jobs"], seq, str(wt), branch="feat/c", head_start=start, head_end=end, task_id="same")
           for seq, start, end in ((7, "c0", "c1"), (4, "c1", "c2"), (1, "c2", "c3"))]
    gh = FakeGh({"feat/c": [pr("MERGED", "c0", "c1", "c2", "c3")]})
    summary = reconcile(env, gh)
    assert gh.calls == [(URL, "feat/c")]  # кэш на запуск: три задания — один вызов gh
    rows = rows_by_job(summary)
    assert [rows[job]["verdict"] for job in ids] == ["return", "return", "accept"]
    assert summary["groups"] == 1 and summary["gh_calls"] == 1


def test_failed_run_with_merged_commit_is_still_accepted(env):
    """Вердикт — о работе, не о процессе: задание упало после коммита, коммит в слитом PR — accept."""
    wt = env["tmp"] / "wt-fail"
    write_origin(wt)
    job = make_job(env["jobs"], 3, str(wt), branch="feat/f", head_start="c0", head_end="c1",
                   status="failed")
    summary = reconcile(env, FakeGh({"feat/f": [pr("MERGED", "c0", "c1")]}))
    assert rows_by_job(summary)[job]["verdict"] == "accept"


# --- без записи: причины -------------------------------------------------------------------------


@pytest.mark.parametrize("prs,reason", [
    ([], "no_pr"),
    ([pr("OPEN", "c0", "c1")], "pending"),
    ([pr("CLOSED", "c0", "c1")], "closed_unmerged"),
    ([pr("MERGED", "c0", "c9")], "not_in_pr"),
])
def test_no_verdict_reasons(env, prs, reason):
    wt = env["tmp"] / f"wt-{reason}"
    write_origin(wt)
    job = make_job(env["jobs"], 3, str(wt), branch="feat/x", head_start="c0", head_end="c1")
    summary = reconcile(env, FakeGh({"feat/x": prs}))
    rows = rows_by_job(summary)
    assert rows[job]["verdict"] is None and rows[job]["reason"] == reason
    assert summary["reasons"] == {reason: 1} and verdicts() == []


def test_open_and_closed_pr_numbers_are_reported(env):
    """Без вердикта всё равно видно, какой PR открыт или закрыт без слияния."""
    opened, closed = env["tmp"] / "wt-po", env["tmp"] / "wt-pc"
    for path in (opened, closed):
        write_origin(path)
    pending = make_job(env["jobs"], 3, str(opened), branch="feat/po", head_start="c0", head_end="c1")
    shut = make_job(env["jobs"], 4, str(closed), branch="feat/pc", head_start="c0", head_end="c1")
    gh = FakeGh({"feat/po": [pr("OPEN", "c0", "c1", number=31)],
                 "feat/pc": [pr("CLOSED", "c0", "c1", number=32)]})
    rows = rows_by_job(reconcile(env, gh))
    assert (rows[pending]["reason"], rows[pending]["pr"]) == ("pending", 31)
    assert (rows[shut]["reason"], rows[shut]["pr"]) == ("closed_unmerged", 32)


def test_closed_then_merged_prs_on_one_branch_count_as_merged(env):
    """--state all: закрытый и слитый PR одной ветки — слитый решает."""
    wt = env["tmp"] / "wt-reopen"
    write_origin(wt)
    job = make_job(env["jobs"], 3, str(wt), branch="feat/re", head_start="c0", head_end="c1")
    prs = [pr("CLOSED", "c0", number=1), pr("MERGED", "c0", "c1", number=2)]
    summary = reconcile(env, FakeGh({"feat/re": prs}))
    assert rows_by_job(summary)[job]["verdict"] == "accept"


def test_pr_merged_into_another_branch_is_not_acceptance(env):
    """Приёмка — PR, слитый в main. Слитый в другую ветку (стек, интеграционная ветка) не даёт
    ни accept, ни return: причина not_main с номером и базой PR, записи нет; ветка по
    умолчанию репозитория не запрашивается — отдельного вызова gh нет."""
    wt = env["tmp"] / "wt-notmain"
    write_origin(wt)
    first = make_job(env["jobs"], 5, str(wt), branch="feat/nm", head_start="c0", head_end="c1")
    second = make_job(env["jobs"], 2, str(wt), branch="feat/nm", head_start="c1", head_end="c2")
    prs = [pr("OPEN", "c0", "c1", number=1, base="main"),
           pr("MERGED", "c0", "c1", "c2", number=2, base="develop")]
    gh = FakeGh({"feat/nm": prs})
    summary = reconcile(env, gh)
    rows = rows_by_job(summary)
    assert {rows[job]["verdict"] for job in (first, second)} == {None}
    assert {rows[job]["reason"] for job in (first, second)} == {"not_main"}
    assert rows[second]["pr"] == 2 and rows[second]["base"] == "develop"
    assert summary["reasons"] == {"not_main": 2} and verdicts() == []
    assert gh.calls == [(URL, "feat/nm")]


def test_accept_row_names_base_main(env):
    wt = env["tmp"] / "wt-base"
    write_origin(wt)
    make_job(env["jobs"], 3, str(wt), branch="feat/bm", head_start="c0", head_end="c1")
    summary = reconcile(env, FakeGh({"feat/bm": [pr("MERGED", "c0", "c1", number=5)]}))
    assert summary["jobs"][0]["base"] == "main" and summary["jobs"][0]["pr"] == 5


def test_not_in_pr_becomes_return_when_a_later_round_is_merged(env):
    """Коммит круга исчез из PR (переписан), но позже по ветке слит следующий круг — возврат."""
    wt = env["tmp"] / "wt-rework"
    write_origin(wt)
    gone = make_job(env["jobs"], 6, str(wt), branch="feat/r", head_start="c0", head_end="cX", task_id="same")
    make_job(env["jobs"], 2, str(wt), branch="feat/r", head_start="cX", head_end="c1", task_id="same")
    summary = reconcile(env, FakeGh({"feat/r": [pr("MERGED", "c0", "c1")]}))
    rows = rows_by_job(summary)
    assert (rows[gone]["verdict"], rows[gone]["reason"]) == ("return", None)
    assert [v["verdict"] for v in verdicts()] == ["return", "accept"]


def test_parallel_round_in_pr_is_not_returned(env):
    """Круг начался раньше конца предыдущего (его старт в истории PR раньше) — не «позже»:
    коммит в PR, но принято последнее задание; записи нет, причина superseded."""
    wt = env["tmp"] / "wt-par"
    write_origin(wt)
    early = make_job(env["jobs"], 5, str(wt), branch="feat/p", head_start="c0", head_end="c2", task_id="same")
    late = make_job(env["jobs"], 2, str(wt), branch="feat/p", head_start="c1", head_end="c3", task_id="same")
    summary = reconcile(env, FakeGh({"feat/p": [pr("MERGED", "c0", "c1", "c2", "c3")]}))
    rows = rows_by_job(summary)
    assert (rows[early]["verdict"], rows[early]["reason"]) == (None, "superseded")
    assert rows[late]["verdict"] == "accept"
    assert [v["verdict"] for v in verdicts()] == ["accept"]


def test_no_commit_alone_needs_no_gh(env):
    """head_end == head_start — агент не коммитил: причины no_commit, записи нет, gh не вызван."""
    idle = env["tmp"] / "wt-idle"
    write_origin(idle)
    make_job(env["jobs"], 3, str(idle), branch="feat/idle", head_start="c0", head_end="c0")
    gh = FakeGh({})
    summary = reconcile(env, gh)
    assert gh.calls == [] and summary["groups"] == 0
    assert summary["reasons"] == {"no_commit": 1} and verdicts() == []


def test_no_commit_next_to_a_merged_round(env):
    """В смешанной группе некоммитившее задание остаётся no_commit и не становится возвратом."""
    mixed = env["tmp"] / "wt-mixed"
    write_origin(mixed)
    idle = make_job(env["jobs"], 4, str(mixed), branch="feat/mix", head_start="c1", head_end="c1")
    make_job(env["jobs"], 2, str(mixed), branch="feat/mix", head_start="c1", head_end="c2")
    summary = reconcile(env, FakeGh({"feat/mix": [pr("MERGED", "c1", "c2")]}))
    assert rows_by_job(summary)[idle]["reason"] == "no_commit"
    assert summary["reasons"] == {"no_commit": 1, "accept": 1}
    assert [v["verdict"] for v in verdicts()] == ["accept"]


def test_gh_error_writes_nothing(env):
    wt = env["tmp"] / "wt-err"
    write_origin(wt)
    job = make_job(env["jobs"], 3, str(wt), branch="feat/e", head_start="c0", head_end="c1")
    summary = reconcile(env, FakeGh({}, fail=True))
    assert rows_by_job(summary)[job]["reason"] == "gh_error"
    assert summary["reasons"] == {"gh_error": 1} and verdicts() == []
    assert "gh exit 1" not in json.dumps(summary)  # вывод gh в сводку не попадает


def test_per_run_gh_limit_skips_older_groups_with_budget(env):
    """Лимит вызовов на запуск: новые группы первыми, старые сверх лимита — budget; счётчик
    фейка показывает ровно лимит вызовов."""
    first, second = env["tmp"] / "wt-l1", env["tmp"] / "wt-l2"
    for path in (first, second):
        write_origin(path)
    make_job(env["jobs"], 1, str(first), branch="feat/new", head_start="c0", head_end="c1")
    old = make_job(env["jobs"], 6, str(second), branch="feat/old", head_start="c0", head_end="c1")
    gh = FakeGh({"feat/new": [pr("MERGED", "c0", "c1")], "feat/old": [pr("MERGED", "c0", "c1")]})
    summary = reconcile(env, gh, gh_limit=1)
    assert gh.calls == [(URL, "feat/new")]
    assert rows_by_job(summary)[old]["reason"] == "budget"
    assert summary["reasons"] == {"accept": 1, "budget": 1}
    assert summary["gh_limit"] == 1


def test_shared_budget_refusal_means_no_gh_call(env):
    """Общий бюджет хоста не дал единицу — gh не вызывается, причина budget."""
    wt = env["tmp"] / "wt-shared"
    write_origin(wt)
    job = make_job(env["jobs"], 3, str(wt), branch="feat/s", head_start="c0", head_end="c1")
    gh, budget = FakeGh({"feat/s": [pr("MERGED", "c0", "c1")]}), FakeBudget(allows=False)
    summary = reconcile(env, gh, budget=budget)
    assert budget.calls == 1 and gh.calls == []
    assert rows_by_job(summary)[job]["reason"] == "budget" and verdicts() == []
    assert summary["shared_budget"] == "exhausted"


def test_shared_budget_lock_does_not_stall_reconcile(env):
    import fcntl
    import threading

    wt = env["tmp"] / "locked"
    write_origin(wt)
    make_job(env["jobs"], 1, str(wt), branch="locked", head_start="c0", head_end="c1")
    budget = hw_scores.shared_gh_budget()
    budget.lock.parent.mkdir(parents=True, exist_ok=True)
    with budget.lock.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        release = threading.Timer(0.8, lambda: fcntl.flock(lock, fcntl.LOCK_UN))
        release.start()
        try:
            started = time.monotonic()
            jobs = hw_scores.collect_job_results(root=env["jobs"], days=14, now=NOW)
            summary = hw_scores.reconcile_verdicts(jobs, [], gh_runner=FakeGh({}), origin_of=at(),
                                                   budget=budget, time_budget_s=0.3)
            assert time.monotonic() - started < 0.5
            assert summary["reasons"] in ({"budget": 1}, {"budget_time": 1})
        finally:
            release.join()


def test_shared_budget_takes_one_unit_per_call(env):
    wt = env["tmp"] / "wt-shared-ok"
    write_origin(wt)
    make_job(env["jobs"], 3, str(wt), branch="feat/s1", head_start="c0", head_end="c1")
    make_job(env["jobs"], 4, str(wt), branch="feat/s2", head_start="c0", head_end="c1")
    budget = FakeBudget(allows=True)
    summary = reconcile(env, FakeGh({}), budget=budget)
    assert budget.calls == 2 == summary["gh_calls"] and summary["shared_budget"] == "ok"


def test_groups_by_repo_and_branch_one_call_each(env):
    """Две рабочие копии одного репозитория — одна группа; другой репозиторий — свой вызов."""
    a, b, c = env["tmp"] / "wt-r1", env["tmp"] / "wt-r2", env["tmp"] / "wt-r3"
    for path in (a, b):
        write_origin(path)
    write_origin(c, OTHER_URL)
    make_job(env["jobs"], 5, str(a), branch="feat/g", head_start="c0", head_end="c1", task_id="same")  # ранний круг
    make_job(env["jobs"], 3, str(b), branch="feat/g", head_start="c1", head_end="c2", task_id="same")  # поздний
    make_job(env["jobs"], 4, str(c), branch="feat/g", head_start="c0", head_end="c1")
    gh = FakeGh({"feat/g": [pr("MERGED", "c0", "c1", "c2")]})
    summary = reconcile(env, gh, origin=lambda workdir: (
        (OTHER_URL if workdir == str(c) else URL), "workdir"))
    assert sorted(gh.calls) == sorted([(URL, "feat/g"), (OTHER_URL, "feat/g")])
    assert summary["groups"] == 2 and summary["reasons"] == {"accept": 2, "return": 1}


# --- идемпотентность, dry-run, пропуски -----------------------------------------------------------


def test_rerun_is_idempotent(env):
    wt = env["tmp"] / "wt-again"
    write_origin(wt)
    make_job(env["jobs"], 3, str(wt), branch="feat/i", head_start="c0", head_end="c1")
    gh = FakeGh({"feat/i": [pr("MERGED", "c0", "c1")]})
    first = reconcile(env, gh)
    assert first["reasons"] == {"accept": 1}
    second = reconcile(env, gh)  # у задания уже есть вердикт — gh не нужен, записи нет
    assert second["reasons"] == {} and second["skipped"]["has_verdict"] == 1
    assert gh.calls == [(URL, "feat/i")]
    assert [v["verdict"] for v in verdicts()] == ["accept"]


def test_manual_verdict_counts_as_existing(env):
    """Вердикт человека по заданию (без source) тоже закрывает вопрос: reconcile его не повторяет."""
    wt = env["tmp"] / "wt-manual"
    write_origin(wt)
    job = make_job(env["jobs"], 3, str(wt), branch="feat/u", head_start="c0", head_end="c1")
    hw_scores.cmd_score(job, "return")
    gh = FakeGh({"feat/u": [pr("MERGED", "c0", "c1")]})
    summary = reconcile(env, gh)
    assert gh.calls == [] and summary["skipped"]["has_verdict"] == 1
    assert [(v["verdict"], v.get("source")) for v in verdicts()] == [("return", None)]


def test_review_route_verdict_blocks_reconcile(env):
    """Вердикт маршрута ревью (#663, source: review) закрывает вопрос как ручной:
    сверка с PR остаётся независимым источником и не дублирует записанный вердикт."""
    wt = env["tmp"] / "wt-rev"
    write_origin(wt)
    job = make_job(env["jobs"], 3, str(wt), branch="feat/rev", head_start="c0", head_end="c1")
    hw_scores.append_record({"ts": time.time(), "kind": "verdict", "job_id": job, "chain": None,
                             "repo": "repo", "agent": "cheap-agent", "model": "cheap-model",
                             "effort": "high", "task_type": "code", "verdict": "return",
                             "owner": None, "source": "review"})
    gh = FakeGh({"feat/rev": [pr("MERGED", "c0", "c1")]})
    summary = reconcile(env, gh)
    assert gh.calls == [] and summary["skipped"]["has_verdict"] == 1
    assert [(v["verdict"], v.get("source")) for v in verdicts()] == [("return", "review")]


def test_review_route_after_a_manual_verdict_writes_no_second_verdict(env):
    """Находка 2 ревью #663: ревью ПОСЛЕ ручного score — без второй записи: вопрос по заданию уже
    закрыт вердиктом, в итоге ревью примечание «уже записан». Слово ревьюера видно в итоге, но в
    статистику связки второй вердикт не попадает."""
    wt = env["tmp"] / "wt-late"
    write_origin(wt)
    sha = "c" * 40
    job = make_job(env["jobs"], 3, str(wt), branch="feat/late", head_start="c0", head_end=sha)
    clean_end(env["jobs"] / job)
    hw_scores.cmd_score(job, "accept")
    out = hw_scores.record_review_verdict(job, {
        "job_id": "job-late-review", "status": "ok", "workdir": str(wt), "head_start": sha, "head_end": sha,
        "answer": f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {sha}\n"})
    assert out["review_verdict"] == "return" and "уже записан" in out["review_verdict_note"]
    assert "ручной score" in out["review_verdict_note"]
    assert [(v["verdict"], v.get("source")) for v in verdicts()] == [("accept", None)]
    assert hw_scores.decision_path(job).is_file()


def test_review_route_after_a_pr_merge_verdict_is_written(env):
    """Круг 4: свёртка с PR (pr_merge) — факт о PR, не вердикт: она не блокирует запись вердикта
    ревью. В журнале обе записи; файл вердикта — в папке задания."""
    wt = env["tmp"] / "wt-late"
    write_origin(wt)
    sha = "c" * 40
    job = make_job(env["jobs"], 3, str(wt), branch="feat/late", head_start="c0", head_end=sha)
    assert reconcile(env, FakeGh({"feat/late": [pr("MERGED", "c0", sha)]}))["reasons"] == {"accept": 1}
    clean_end(env["jobs"] / job)
    out = hw_scores.record_review_verdict(job, {
        "job_id": "job-late-review", "status": "ok", "workdir": str(wt), "head_start": sha, "head_end": sha,
        "answer": f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {sha}\n"})
    assert out["review_verdict"] == "return" and "review_verdict_note" not in out
    assert [(v["verdict"], v.get("source")) for v in verdicts()] == [("accept", "pr_merge"), ("return", "review")]
    assert hw_scores.decision_path(job).is_file()
    # повторная свёртка задание не трогает: вопрос закрыт вердиктом ревью
    again = reconcile(env, FakeGh({"feat/late": [pr("MERGED", "c0", sha)]}))
    assert again["skipped"]["has_verdict"] == 1 and len(verdicts()) == 2


def publish_decision_file(env, job: str, sha: str = "c" * 40, verdict: str = "return") -> dict:
    """Файл решения в каталоге хранилища — без строки журнала."""
    record = hw_scores._verdict_record(hw_scores.verdict_key(env["jobs"] / job), verdict, source="review", sha=sha)
    hw_scores.scores_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    assert hw_scores._publish_decision_file(hw_scores.decision_path(job), record)
    return record


def test_review_decision_file_without_journal_closes_reconcile(env, monkeypatch, capsys):
    """#663 v2: файл решения без журнала — задание оценено, свёртка не пишет PR-вердикт."""
    wt = env["tmp"] / "wt-file"
    write_origin(wt)
    sha = "c" * 40
    job = make_job(env["jobs"], 3, str(wt), branch="feat/file", head_start="c0", head_end=sha, clock=time.time())
    publish_decision_file(env, job, sha)
    calls = fake_gh_on_path(env, monkeypatch, {"feat/file": [pr("MERGED", "c0", sha)]})
    assert hw_run.main(["score", "--reconcile", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["skipped"]["has_verdict"] == 1 and summary["written"] == {}
    assert not calls.exists() or not calls.read_text(encoding="utf-8").strip()


def test_reconcile_skips_jobs_with_decision_files_on_large_journal(env, monkeypatch):
    """#663 v2: свёртка при большом журнале видит файлы решений и не пишет PR-вердикт."""
    records = [{"ts": NOW - i, "kind": "run", "job_id": f"job-bulk-{i}", "repo": "repo", "agent": "cheap-agent",
                "model": "cheap-model", "effort": "high", "task_type": "code", "status": "ok", "rc": 0,
                "elapsed_s": 600} for i in range(6000)]
    store = hw_scores.scores_path()
    store.parent.mkdir(mode=0o700, parents=True)
    store.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    store.chmod(0o600)
    jobs = []
    for seq in (1, 2, 3):
        wt = env["tmp"] / f"wt-{seq}"
        write_origin(wt)
        jobs.append(make_job(env["jobs"], seq, str(wt), branch=f"feat/bulk{seq}", head_start="c0", head_end="c" * 40))
    for job in jobs:
        publish_decision_file(env, job)
    fake_gh_on_path(env, monkeypatch, {})
    summary = hw_scores.cmd_reconcile(days=14, now=NOW, as_json=True, time_budget_s=1.0)
    assert summary["skipped"]["has_verdict"] == 3


def test_reconcile_racing_a_verdict_written_after_the_read_duplicates_nothing(env):
    """Гонка чтение→запись (#663, находка 2 ревью): вердикт записан после чтения хранилища,
    но до записи свёртки (параллельное ревью или ручной score) — под блокировкой свёртка видит
    его и не пишет второй."""
    wt = env["tmp"] / "wt-race"
    write_origin(wt)
    job = make_job(env["jobs"], 3, str(wt), branch="feat/race", head_start="c0", head_end="c1")
    stale = hw_scores.read_records()  # устаревшее чтение: вердикта ещё нет
    hw_scores.cmd_score(job, "return")  # записан между чтением и записью свёртки
    gh = FakeGh({"feat/race": [pr("MERGED", "c0", "c1")]})
    summary = hw_scores.reconcile_verdicts(
        hw_scores.collect_job_results(root=env["jobs"], days=14, now=NOW), stale,
        gh_runner=gh, origin_of=at())
    assert summary["written"] == {} and summary["skipped"]["has_verdict"] == 1
    assert [(v["verdict"], v.get("source")) for v in verdicts()] == [("return", None)]


def test_dry_run_writes_nothing(env):
    wt = env["tmp"] / "wt-dry"
    write_origin(wt)
    make_job(env["jobs"], 3, str(wt), branch="feat/d", head_start="c0", head_end="c1")
    summary = reconcile(env, FakeGh({"feat/d": [pr("MERGED", "c0", "c1")]}), dry_run=True)
    assert summary["dry_run"] is True and summary["reasons"] == {"accept": 1}
    assert summary["written"] == {} and summary["confirmed"] == 0
    assert not hw_scores.scores_path().exists()


def test_dry_run_still_reports_key_refusal(env):
    """Dry-run решает всё, кроме записи: отказ ключа виден заранее."""
    wt = env["tmp"] / "wt-drykey"
    write_origin(wt)
    job = make_job(env["jobs"], 3, str(wt), branch="feat/dk", head_start="c0", head_end="c1",
                   agent="ghost-agent", model="ghost-model")
    summary = reconcile(env, FakeGh({"feat/dk": [pr("MERGED", "c0", "c1")]}), dry_run=True)
    assert rows_by_job(summary)[job]["reason"] == "no_key" and not hw_scores.scores_path().exists()


def test_old_jobs_without_branch_or_head_and_reviews_are_skipped(env):
    """Старые задания (без branch/head_end — поля появились с аудитом П7) и review пропускаются
    счётчиками, без причин и без вызова gh."""
    wt = env["tmp"] / "wt-old"
    write_origin(wt)
    make_job(env["jobs"], 6, str(wt))  # старое: ни ветки, ни head_end
    make_job(env["jobs"], 5, str(wt), branch="feat/nb")  # ветка есть, head_end нет
    make_job(env["jobs"], 4, str(wt), branch="feat/ok", head_start="c0", head_end="c1",
             mode="review")  # review не бывает приёмкой правки
    make_job(env["jobs"], 7, str(wt), branch="--inject", head_start="c0", head_end="c1")
    live = make_job(env["jobs"], 2, str(wt), branch="feat/live", head_start="c0", head_end="c1")
    gh = FakeGh({"feat/live": [pr("OPEN", "c0", "c1")]})
    summary = reconcile(env, gh)
    assert summary["skipped"] == {"not_implementation": 1, "no_branch": 1, "no_head_end": 1,
                                  "bad_branch": 1, "has_verdict": 0}
    assert gh.calls == [(URL, "feat/live")]
    assert [row["job_id"] for row in summary["jobs"]] == [live]
    assert rows_by_job(summary)[live]["reason"] == "pending"


def test_write_failure_refuses_like_score(env, monkeypatch):
    """Журнал не принимает запись — pr_merge остаётся только в файле решения, без строки журнала."""
    wt = env["tmp"] / "wt-wf"
    write_origin(wt)

    def refuse(*args, **kwargs):
        raise OSError("read-only")

    monkeypatch.setattr(hw_scores, "_append_journal_locked", lambda *a, **k: False)
    job = make_job(env["jobs"], 3, str(wt), branch="feat/w", head_start="c0", head_end="c1")
    summary = reconcile(env, FakeGh({"feat/w": [pr("MERGED", "c0", "c1")]}))
    assert summary["written"] == {"accept": 1} and verdicts() == []
    assert hw_scores.decision_path(job).is_file()  # файл решения pr_merge есть, журнал не дописан


# --- репозиторий удалённой рабочей копии ------------------------------------------------------------


def test_vanished_workdir_uses_ancestor_repo_confirmed_by_run_record(env):
    """Копия удалена (ветка слита, worktree снят): репозиторий — ближайший существующий
    каталог выше с .git, но только когда имя репо из записи run совпадает."""
    base = env["tmp"] / "main-wt"
    write_origin(base)
    job = make_job(env["jobs"], 3, str(base / "job-wt"), branch="feat/v", head_start="c0", head_end="c1")
    seed_run(job, 3, repo="repo")
    gh = FakeGh({"feat/v": [pr("MERGED", "c0", "c1")]})
    summary = reconcile(env, gh, origin=hw_scores.workdir_origin)
    assert gh.calls == [(URL, "feat/v")]
    assert rows_by_job(summary)[job]["verdict"] == "accept"
    assert rows_by_job(summary)[job]["repo_source"] == "ancestor"


def test_vanished_workdir_without_confirmation_is_no_repo(env):
    """Выше удалённой копии — репозиторий с другим именем, записи run нет или копии выше
    нет вовсе: репозиторий неизвестен, причина no_repo, gh не вызывается."""
    stranger_base = env["tmp"] / "other-wt"
    write_origin(stranger_base, OTHER_URL)  # короткое имя «other»
    stranger = make_job(env["jobs"], 6, str(stranger_base / "x"), branch="feat/n1",
                        head_start="c0", head_end="c1")
    seed_run(stranger, 6, repo="repo")  # запись run называет другое репо — не совпало
    unlogged_base = env["tmp"] / "quiet-wt"
    write_origin(unlogged_base)
    unlogged = make_job(env["jobs"], 5, str(unlogged_base / "y"), branch="feat/n2",
                        head_start="c0", head_end="c1")  # записи run нет — подтвердить нечем
    orphan = make_job(env["jobs"], 4, str(env["tmp"] / "nowhere" / "z"), branch="feat/n3",
                      head_start="c0", head_end="c1")  # выше нет ни одного .git
    seed_run(orphan, 4, repo="repo")
    gh = FakeGh({})
    summary = reconcile(env, gh, origin=hw_scores.workdir_origin)
    assert gh.calls == []
    rows = rows_by_job(summary)
    assert {rows[job]["reason"] for job in (stranger, unlogged, orphan)} == {"no_repo"}
    assert summary["reasons"] == {"no_repo": 3} and verdicts() == []


def test_workdir_without_origin_is_no_repo(env):
    noorigin = env["tmp"] / "wt-noorigin"
    (noorigin / ".git").mkdir(parents=True)  # репозиторий без remote origin
    job = make_job(env["jobs"], 3, str(noorigin), branch="feat/o", head_start="c0", head_end="c1")
    gh = FakeGh({})
    summary = reconcile(env, gh, origin=hw_scores.workdir_origin)
    assert summary["reasons"] == {"no_repo": 1} and gh.calls == []
    assert rows_by_job(summary)[job]["reason"] == "no_repo"


def test_workdir_origin_reads_git_config_text_without_git(env):
    """Источник репозитория — текст .git/config (git не запускается): (URL, откуда)."""
    live, gone = env["tmp"] / "live", env["tmp"] / "gone"
    write_origin(live)
    assert hw_scores.workdir_origin(str(live)) == (URL, "workdir")
    (live / "sub" / "dir").mkdir(parents=True)  # задание в подкаталоге копии
    assert hw_scores.workdir_origin(str(live / "sub" / "dir")) == (URL, "workdir")
    # подкаталог удалён: URL тот же, но источник уже «предок» — нужно подтверждение записью run
    assert hw_scores.workdir_origin(str(live / "removed")) == (URL, "ancestor")
    assert hw_scores.workdir_origin("/nonexistent-audit-p6-repo/here") == (None, "none")
    assert hw_scores.workdir_origin("") == (None, "none")
    (gone / ".git").mkdir(parents=True)
    (gone / ".git" / "config").write_text('[remote "upstream"]\n\turl = x\n', encoding="utf-8")
    assert hw_scores.workdir_origin(str(gone)) == (None, "none")  # origin нет — не годится


# --- ключ и хранилище -------------------------------------------------------------------------------


def test_key_refused_by_score_path_is_no_key(env):
    """Связки нет в текущем roster — тот же отказ, что у score: причина no_key, записи нет."""
    wt = env["tmp"] / "wt-key"
    write_origin(wt)
    job = make_job(env["jobs"], 3, str(wt), branch="feat/k", head_start="c0", head_end="c1",
                   agent="ghost-agent", model="ghost-model")
    summary = reconcile(env, FakeGh({"feat/k": [pr("MERGED", "c0", "c1")]}))
    assert rows_by_job(summary)[job]["reason"] == "no_key" and verdicts() == []
    assert summary["reasons"] == {"no_key": 1}


def test_reader_keeps_pr_merge_source_and_drops_unknown_source():
    base = {"ts": NOW, "kind": "verdict", "job_id": "j", "chain": None, "repo": "r",
            "agent": "a", "model": "m", "effort": "high", "task_type": "code",
            "verdict": "accept", "owner": None}
    assert hw_scores._well_formed({**base, "source": "pr_merge"})
    assert not hw_scores._well_formed({**base, "source": "selfie"})
    assert hw_scores._well_formed(base)  # ручной вердикт без source — как раньше


def test_score_and_reconcile_share_one_record_shape(env):
    """Ручной score не пишет source; reconcile пишет pr_merge; остальные поля совпадают."""
    wt = env["tmp"] / "wt-shape"
    write_origin(wt)
    job = make_job(env["jobs"], 3, str(wt), branch="feat/s1", head_start="c0", head_end="c1")
    other = make_job(env["jobs"], 4, str(wt), branch="feat/s2", head_start="c0", head_end="c1")
    manual = hw_scores.cmd_score(other, "accept")
    assert "source" not in manual and manual["kind"] == "verdict"
    reconcile(env, FakeGh({"feat/s1": [pr("MERGED", "c0", "c1")]}))
    merged = next(v for v in verdicts() if v["job_id"] == job)
    assert set(merged) == set(manual) | {"source"} and merged["source"] == "pr_merge"


# --- stats: источники вердиктов, status=ok — не приёмка ---------------------------------------------


def test_stats_counts_verdict_sources_and_separates_ok_from_accept(env):
    wt = env["tmp"] / "wt-st"
    write_origin(wt)
    merged = make_job(env["jobs"], 3, str(wt), branch="feat/st", head_start="c0", head_end="c1")
    idle = make_job(env["jobs"], 5, str(wt), branch="feat/st", head_start="c0", head_end="c0")
    seed_run(merged, 3)
    seed_run(idle, 5)  # ok, но коммита нет: приёмкой не становится
    reconcile(env, FakeGh({"feat/st": [pr("MERGED", "c0", "c1")]}))
    data = hw_scores.cmd_stats(as_json=True)
    assert data["verdict_sources"] == {"pr_merge": 1}
    row = data["keys"][0]
    assert row["n"] == 3  # два прогона ok + один вердикт
    assert row["accept_share"] is None  # pr_merge не входит в effective_verdict для качества
    text = hw_scores.render_stats(data)
    assert "pr_merge 1" in text and "status=ok" in text and "manual" not in text
    hw_scores.cmd_score(idle, "return")
    data = hw_scores.cmd_stats(as_json=True)
    assert data["verdict_sources"] == {"manual": 1, "pr_merge": 1}
    assert data["keys"][0]["accept_share"] == 0.0  # решение — только ручной return по idle
    assert "manual 1" in hw_scores.render_stats(data) and "pr_merge 1" in hw_scores.render_stats(data)


def test_sequence_return_does_not_affect_stats_or_score(env):
    base = {"ts": NOW, "kind": "verdict", "job_id": "job-x", "agent": "cheap-agent",
            "model": "cheap-model", "effort": "high", "task_type": "code", "verdict": "accept"}
    sequence = {**base, "job_id": "job-y", "verdict": "return", "source": "pr_sequence"}
    assert hw_scores._well_formed(sequence)
    scoring = hw_scores.load_scoring()
    before = hw_scores.compute_stats([base], scoring, now=NOW)
    after = hw_scores.compute_stats([base, sequence], scoring, now=NOW)
    assert after["keys"][0]["accept_share"] == 1.0
    assert after["keys"][0]["n"] == before["keys"][0]["n"]
    assert hw_scores.key_score([base, sequence], 14, 1, NOW) == hw_scores.key_score([base], 14, 1, NOW)
    assert after["verdict_sources"]["pr_sequence"] == 1
    assert "pr_sequence 1" in hw_scores.render_stats(after)


def test_sequence_does_not_change_speed_choice(env, monkeypatch):
    monkeypatch.setattr(hw_scores, "pick_agent_and_effort", lambda *a, **kw: ("cheap-agent", "high"))
    base = {"ts": NOW, "job_id": "job-spd", "agent": "cheap-agent", "model": "cheap-model",
            "effort": "high", "task_type": "code"}
    accept = {**base, "kind": "verdict", "verdict": "accept", "repo": "repo"}
    sequence = {**base, "kind": "verdict", "verdict": "return", "source": "pr_sequence", "repo": "repo"}
    run = {**base, "kind": "run", "tokens_source": "reported", "elapsed_s": 10, "repo": "repo", "status": "ok", "rc": 0}
    scoring = hw_scores.load_scoring()
    scoring.update(speed_min_samples=1, quality_threshold=0.75)
    before = hw_scores._speed_choice(["cheap-model"], [], [accept, run], "code", scoring)
    assert before is not None
    assert hw_scores._speed_choice(["cheap-model"], [], [accept, run, sequence], "code", scoring) == before


def test_stats_without_verdicts_says_ok_is_not_acceptance(env):
    seed_run("job-x", 1)
    data = hw_scores.cmd_stats(as_json=True)
    assert data["verdict_sources"] == {}
    assert data["keys"][0]["accept_share"] is None  # status=ok приёмкой не считается
    assert "вердиктов нет" in hw_scores.render_stats(data)


# --- CLI ---------------------------------------------------------------------------------------------

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
scenario = json.loads(Path(os.environ["FAKE_GH_SCENARIO"]).read_text())
with open(os.environ["FAKE_GH_CALLS"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(args) + "\n")
if scenario.get("error"):
    sys.stderr.write("gh unavailable\n")
    sys.exit(1)
print(json.dumps(scenario["prs"].get(args[args.index("--head") + 1], [])))
'''


def fake_gh_on_path(env, monkeypatch, prs_by_branch: dict | None = None, error=False) -> Path:
    scenario, calls = env["tmp"] / "scenario.json", env["tmp"] / "gh-calls.jsonl"
    scenario.write_text(json.dumps({"prs": prs_by_branch or {}, "error": error}), encoding="utf-8")
    monkeypatch.setenv("FAKE_GH_SCENARIO", str(scenario))
    monkeypatch.setenv("FAKE_GH_CALLS", str(calls))
    script = env["bin"] / "gh"
    script.write_text(FAKE_GH, encoding="utf-8")
    script.chmod(0o755)
    return calls


def test_cli_dry_run_json_calls_fake_gh_once_and_takes_shared_budget(env, monkeypatch, capsys):
    wt = env["tmp"] / "wt-cli"
    write_origin(wt)
    make_job(env["jobs"], 3, str(wt), branch="feat/cli", head_start="c0", head_end="c1",
                    clock=time.time())
    calls = fake_gh_on_path(env, monkeypatch, {"feat/cli": [pr("MERGED", "c0", "c1", number=7)]})
    assert hw_run.main(["score", "--reconcile", "--dry-run", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["dry_run"] is True and summary["reasons"] == {"accept": 1}
    assert summary["days"] == 14 and summary["gh_calls"] == 1 and summary["shared_budget"] == "ok"
    argv = json.loads(calls.read_text(encoding="utf-8").splitlines()[0])
    assert argv[:3] == ["pr", "list", "--repo"] and argv[3] == URL
    assert argv[argv.index("--head") + 1] == "feat/cli"
    assert argv[argv.index("--state") + 1] == "all"
    assert argv[argv.index("--json") + 1] == GH_FIELDS
    assert URL not in json.dumps(summary)  # URL не печатается — только короткое имя репо
    assert set(summary["jobs"][0]) == {"job_id", "verdict", "reason", "pr", "base", "repo", "branch",
                                       "repo_source"}
    state = json.loads((env["tmp"] / "gh-budget.json").read_text(encoding="utf-8"))
    assert state["used"] == 1  # вызов учтён общим счётчиком хоста
    assert not hw_scores.scores_path().exists()


def test_cli_real_run_writes_and_rerun_is_idempotent(env, monkeypatch, capsys):
    wt = env["tmp"] / "wt-cli2"
    write_origin(wt)
    make_job(env["jobs"], 3, str(wt), branch="feat/cli2", head_start="c0", head_end="c1",
                    clock=time.time())
    calls = fake_gh_on_path(env, monkeypatch, {"feat/cli2": [pr("MERGED", "c0", "c1")]})
    assert hw_run.main(["score", "--reconcile", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["written"] == {"accept": 1} and summary["confirmed"] == 1
    assert [(v["verdict"], v["source"]) for v in verdicts()] == [("accept", "pr_merge")]
    assert hw_run.main(["score", "--reconcile", "--json"]) == 0
    again = json.loads(capsys.readouterr().out)
    assert again["written"] == {} and again["skipped"]["has_verdict"] == 1
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1
    assert len(verdicts()) == 1


def test_cli_text_output_lists_reasons_without_task_texts(env, monkeypatch, capsys):
    wt = env["tmp"] / "wt-cli3"
    write_origin(wt)
    make_job(env["jobs"], 3, str(wt), branch="feat/t1", head_start="c0", head_end="c1",
                    clock=time.time())
    fake_gh_on_path(env, monkeypatch, {"feat/t1": [pr("OPEN", "c0", "c1")]})
    assert hw_run.main(["score", "--reconcile", "--dry-run"]) == 0
    text = capsys.readouterr().out
    assert not text.lstrip().startswith("{")  # текст, не JSON
    assert "dry-run" in text and "pending" in text and "feat/t1" in text
    assert "записано" in text


def test_cli_gh_error_is_a_reason_not_a_crash(env, monkeypatch, capsys):
    wt = env["tmp"] / "wt-cli4"
    write_origin(wt)
    make_job(env["jobs"], 3, str(wt), branch="feat/t2", head_start="c0", head_end="c1",
                    clock=time.time())
    calls = fake_gh_on_path(env, monkeypatch, error=True)
    assert hw_run.main(["score", "--reconcile", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["reasons"] == {"gh_error": 1} and summary["gh_calls"] == 1
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1
    assert "unavailable" not in json.dumps(summary)  # stderr gh наружу не идёт
    assert verdicts() == []


def test_cli_no_candidates_spends_no_shared_budget(env, monkeypatch, capsys):
    calls = fake_gh_on_path(env, monkeypatch)
    assert hw_run.main(["score", "--reconcile", "--dry-run", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["gh_calls"] == 0 and "budget" not in summary["reasons"]
    assert not calls.exists() and not (env["tmp"] / "gh-budget.json").exists()


def test_cli_exhausted_shared_budget_never_calls_gh(env, monkeypatch, capsys):
    wt = env["tmp"] / "wt-cli5"
    write_origin(wt)
    make_job(env["jobs"], 3, str(wt), branch="feat/t3", head_start="c0", head_end="c1",
                    clock=time.time())
    calls = fake_gh_on_path(env, monkeypatch, {"feat/t3": [pr("MERGED", "c0", "c1")]})
    (env["tmp"] / "gh-budget.json").write_text(json.dumps(
        {"schema": 1, "window": int(time.time() // 3600), "used": 1, "limit": 1}), encoding="utf-8")
    monkeypatch.setenv("HW_CI_GH_BUDGET", "1")
    assert hw_run.main(["score", "--reconcile", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["reasons"] == {"budget": 1} and summary["shared_budget"] == "exhausted"
    assert summary["gh_calls"] == 0 and not calls.exists() and verdicts() == []


def test_cli_refuses_mixed_score_arguments(env, capsys):
    """score --reconcile не принимает JOB/--verdict; без --reconcile нужны JOB и --verdict;
    --gh-limit и --days — положительные."""
    for argv in (["score", "--reconcile", "job-x", "--verdict", "accept"],
                 ["score", "--reconcile", "--verdict", "accept"],
                 ["score"], ["score", "job-x"],
                 ["score", "job-x", "--verdict", "accept", "--dry-run"],
                 ["score", "job-x", "--verdict", "accept", "--json"],
                 ["score", "--reconcile", "--gh-limit", "0", "--dry-run"],
                 ["score", "--reconcile", "--days", "0", "--dry-run"]):
        assert hw_run.main(argv) == 2, argv
        assert json.loads(capsys.readouterr().out)["status"] == "refused"
    assert not hw_scores.scores_path().exists()


def test_time_budget_bounds_scores_lock_wait(env):
    """Занятый flock scores.jsonl не выводит reconcile за предел времени (возврат Codex на f887c4e7)."""
    import fcntl

    wt = env["tmp"] / "scores-locked"
    write_origin(wt)
    make_job(env["jobs"], 1, str(wt), branch="locked-scores", head_start="c0", head_end="c1", task_id="a")
    path = hw_scores.scores_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.chmod(path, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        jobs = hw_scores.collect_job_results(root=env["jobs"], days=14, now=NOW)
        started = time.monotonic()
        with pytest.raises(hw_scores.ScoresError):
            hw_scores.reconcile_verdicts(jobs, [], gh_runner=FakeGh({"locked-scores": [pr("MERGED", "c0", "c1")]}),
                                         origin_of=at(), time_budget_s=0.3)
        assert time.monotonic() - started < 0.3 + 0.1  # без предела ждал бы LOCK_WAIT_S = 2 с
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert verdicts() == []


def test_write_after_deadline_is_skipped_as_budget_time(env, monkeypatch):
    wt = env["tmp"] / "late-write"
    write_origin(wt)
    job = make_job(env["jobs"], 1, str(wt), branch="late", head_start="c0", head_end="c1", task_id="a")
    real = hw_scores._apply_plans

    def slow_apply(*args, **kwargs):
        result = real(*args, **kwargs)
        time.sleep(0.4)  # gh ответил, но время reconcile вышло до записи
        return result

    monkeypatch.setattr(hw_scores, "_apply_plans", slow_apply)
    jobs = hw_scores.collect_job_results(root=env["jobs"], days=14, now=NOW)
    summary = hw_scores.reconcile_verdicts(jobs, [], gh_runner=FakeGh({"late": [pr("MERGED", "c0", "c1")]}),
                                           origin_of=at(), time_budget_s=0.2)
    assert rows_by_job(summary)[job]["reason"] == "budget_time"
    assert summary["written"] in (0, {}) or not summary["written"]
    assert verdicts() == []


def test_lock_exclusive_never_sleeps_past_its_wait(tmp_path, monkeypatch):
    import fcntl
    from types import SimpleNamespace

    clock = [0.0]
    def sleep(seconds):
        assert 0 < seconds <= 0.005 - clock[0]
        clock[0] += seconds

    monkeypatch.setattr(hw_scores, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=sleep))

    path = tmp_path / "lockfile"
    holder = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    waiter = os.open(path, os.O_WRONLY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(OSError):
            hw_scores._lock_exclusive(waiter, 0.005)
        assert clock[0] == 0.005
    finally:
        os.close(waiter)
        os.close(holder)


def test_rerun_keeps_superseded_round_superseded(env):
    """Повторная сверка: принятый круг уже записан, но остаётся контекстом плана — прежний
    параллельный круг не получает второй accept (находка Codex в PR #618)."""
    wt = env["tmp"] / "wt-par-rerun"
    write_origin(wt)
    early = make_job(env["jobs"], 5, str(wt), branch="feat/p", head_start="c0", head_end="c2", task_id="same")
    late = make_job(env["jobs"], 2, str(wt), branch="feat/p", head_start="c1", head_end="c3", task_id="same")
    gh = FakeGh({"feat/p": [pr("MERGED", "c0", "c1", "c2", "c3")]})
    reconcile(env, gh)
    second = reconcile(env, gh)
    rows = rows_by_job(second)
    assert late not in rows  # уже оценён: в кандидаты не попадает
    assert (rows[early]["verdict"], rows[early]["reason"]) == (None, "superseded")
    assert [(v["job_id"], v["verdict"]) for v in verdicts()] == [(late, "accept")]


def test_judged_only_group_spends_no_gh_call(env):
    wt = env["tmp"] / "wt-judged"
    write_origin(wt)
    make_job(env["jobs"], 3, str(wt), branch="feat/j", head_start="c0", head_end="c1", task_id="j")
    gh = FakeGh({"feat/j": [pr("MERGED", "c0", "c1")]})
    reconcile(env, gh)
    calls = len(gh.calls)
    summary = reconcile(env, gh)
    assert len(gh.calls) == calls and summary["groups"] == 0
