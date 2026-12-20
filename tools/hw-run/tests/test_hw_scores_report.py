"""Тесты отчёта hw-run stats --report (решение владельца 23.11.2026, возврат Codex).

Задача = task_id запуска; без него — (рабочая копия, метка label), затем (рабочая копия,
ветка branch); круг приписан связке, которая его делала; запуски без всех ключей в копиях
со следами нескольких задач исключены из «с первого раза» и посчитаны в шапке по запускам
и копиям; честная сортировка (с первого раза → без сбоя → медиана) без составного «эфф.»;
первая ступень — то, что реально выбирает suggest (suggest_choice, не ladder[0]);
платность по cli агента; порог 10 п.п. на точных дробях; подписи n однозначны
(«задач»/«запусков»). Хранилище и задания — во временном каталоге.
"""

import json
import os
import sys
import textwrap
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402
import hw_work_stats  # noqa: E402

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
      - id: cli-agent
        can: [worker]
        cost: cheap
        priority: {worker: 5}
        hw_run:
          cli: pi
          provider: zai
          default_model: cli-model
          models:
            cli-model:
              efforts: {high: high}
              default_effort: high
      - id: paid-agent
        can: [worker]
        cost: paid
        priority: {worker: 9}
        hw_run:
          cli: pi
          provider: openai-codex
          default_model: paid-model
          models:
            paid-model:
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

REGISTRY = textwrap.dedent(
    """
    models:
      cheap-model:
        runtimes: [pi]
      good-model:
        runtimes: [pi]
      cli-model:
        runtimes: [pi]
        paid_runtimes: [pi]
      paid-model:
        runtimes: [pi]
        paid_runtimes: [pi]
    """
)

NOW = 1_800_000_000.0  # фиксированное «сейчас»: окна периодов не плывут


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Временные roster/реестр/задания; отчёт читает только свои временные папки."""
    roster = tmp_path / "roster.yaml"
    roster.write_text(ROSTER, encoding="utf-8")
    registry = tmp_path / "models.yaml"
    registry.write_text(REGISTRY, encoding="utf-8")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry))
    monkeypatch.setenv("HW_RUN_JOBS", str(jobs))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return {"jobs": jobs, "tmp": tmp_path}


def make_job(root: Path, seq: int, workdir: str | None = None, *, agent: str = "cheap-agent",
             model: str = "cheap-model", effort: str = "high", task_type: str = "code",
             mode: str = "implementation", status: str = "ok", elapsed_s: float = 600,
             branch: str | None = None, task_id: str | None = None,
             label: str | None = None) -> str:
    """Папка задания с result.json; время — от NOW назад по seq (большее seq = раньше)."""
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(NOW - seq * 3600))
    job_id = f"job-{stamp}-{seq:06d}"
    folder = root / job_id
    folder.mkdir()
    result = {
        "job_id": job_id, "agent": agent, "model_key": model, "effort": effort,
        "effort_match": None, "mode": mode, "task_type": task_type, "status": status,
        "reason": None if status == "ok" else "failed", "rc": 0 if status == "ok" else 1,
        "elapsed_s": elapsed_s, "workdir": workdir, "branch": branch,
    }
    if task_id is not None:
        result["task_id"] = task_id
    if label is not None:
        result["label"] = label
    (folder / "result.json").write_text(json.dumps(result), encoding="utf-8")
    return job_id


def scoring() -> dict:
    return hw_scores.load_scoring(warn=lambda message: None)


# --- задача по task_id/label, круги своей связке -------------------------------------------------


def test_task_grouping_by_task_id(env):
    """Одна копия, разные task_id — разные задачи; круг приписан той связке, что его делала."""
    jobs = env["jobs"]
    make_job(jobs, 3, "/tmp/wt-mix", task_id="t-a", status="failed")            # круг 1 задачи a
    make_job(jobs, 2, "/tmp/wt-mix", task_id="t-a")                             # круг 2 задачи a
    make_job(jobs, 1, "/tmp/wt-mix", task_id="t-b", agent="good-agent",
             model="good-model")                                                # задача b целиком
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    tasks, excluded = hw_scores.task_rounds(collected)
    assert excluded == 0
    by_key = {t["key"]: t for t in tasks}
    assert set(by_key) == {("id", "t-a"), ("id", "t-b")}
    assert len(by_key[("id", "t-a")]["rounds"]) == 2
    assert by_key[("id", "t-b")]["first_time"] is True
    rows = hw_scores.combo_rows(collected, tasks, min_samples=2)
    cheap = next(r for r in rows if r["agent"] == "cheap-agent")
    good = next(r for r in rows if r["agent"] == "good-agent")
    assert cheap["tasks"] == 1 and cheap["first_time_share"] == 0.0
    assert cheap["avg_rounds"] == 2.0            # свои два круга на своей задаче
    assert good["tasks"] == 1 and good["first_time_share"] == 1.0
    assert good["avg_rounds"] == 1.0


def test_label_fallback_groups_by_label(env):
    """Без task_id, но с меткой label (result.json) задача — по (копия, метка)."""
    jobs = env["jobs"]
    make_job(jobs, 2, "/tmp/wt-lab", label="fix-board", status="failed")
    make_job(jobs, 1, "/tmp/wt-lab", label="fix-board", agent="good-agent",
             model="good-model")
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    tasks, excluded = hw_scores.task_rounds(collected)
    assert excluded == 0
    assert len(tasks) == 1 and tasks[0]["key"] == ("label", "/tmp/wt-lab", "fix-board")
    assert tasks[0]["first_time"] is False
    good = next(r for r in hw_scores.combo_rows(collected, tasks, min_samples=2)
                if r["agent"] == "good-agent")
    assert good["tasks"] == 1 and good["first_time_share"] == 0.0  # возврат: не «с первого раза»


def test_mixed_copy_drops_unkeyed_and_counts_copy(env):
    """В копии есть и keyed, и запуски без ключа: некуда отнести — запуски без ключа не
    становятся задачами, копия одна и посчитана в шапке (по запускам и по копиям)."""
    jobs = env["jobs"]
    make_job(jobs, 3, "/tmp/wt-x", task_id="t-a")
    make_job(jobs, 2, "/tmp/wt-x")                                  # без ключа — исключён
    make_job(jobs, 1, "/tmp/wt-y")                                  # копия без ключей — задача
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    tasks, excluded = hw_scores.task_rounds(collected)
    assert excluded == 1 and excluded.jobs == 1
    assert {t["key"] for t in tasks} == {("id", "t-a"), ("dir", "/tmp/wt-y")}
    data = hw_scores.build_report_data(collected, [], scoring(), days=14, now=NOW, money={})
    assert data["excluded_copies"] == 1 and data["excluded_jobs"] == 1
    text = hw_scores.render_report(data)
    assert "запусков без task_id/label/ветки в копиях с несколькими задачами — 1" in text
    assert "таких копий — 1" in text


def test_multi_key_copy_keys_intact_unkeyed_dropped(env):
    """4–5 разных task_id в одной копии не склеиваются: keyed задачи честные, запуск без
    ключа выброшен, копия посчитана один раз."""
    jobs = env["jobs"]
    make_job(jobs, 5, "/tmp/wt-5", task_id="t-1", agent="good-agent", model="good-model")
    make_job(jobs, 4, "/tmp/wt-5", task_id="t-2", agent="good-agent", model="good-model")
    make_job(jobs, 3, "/tmp/wt-5", task_id="t-3", agent="paid-agent", model="paid-model")
    make_job(jobs, 2, "/tmp/wt-5", task_id="t-4", agent="paid-agent", model="paid-model")
    make_job(jobs, 1, "/tmp/wt-5")                                  # без ключа — исключён
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    tasks, excluded = hw_scores.task_rounds(collected)
    assert excluded == 1
    assert {t["key"] for t in tasks} == {("id", "t-1"), ("id", "t-2"), ("id", "t-3"), ("id", "t-4")}
    good = next(r for r in hw_scores.combo_rows(collected, tasks, min_samples=2)
                if r["agent"] == "good-agent")
    assert good["tasks"] == 2 and good["first_time_share"] == 1.0


def test_workdir_fallback_without_keys(env):
    """Старые запуски без task_id/label: копия без следов нескольких задач = одна задача."""
    jobs = env["jobs"]
    make_job(jobs, 1, "/tmp/wt-one")
    make_job(jobs, 2, "/tmp/wt-three")
    make_job(jobs, 3, "/tmp/wt-three", status="failed")
    make_job(jobs, 4, "/tmp/wt-three")
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    tasks, excluded = hw_scores.task_rounds(collected)
    assert excluded == 0
    by_key = {t["key"]: t for t in tasks}
    assert len(by_key[("dir", "/tmp/wt-one")]["rounds"]) == 1
    assert by_key[("dir", "/tmp/wt-one")]["first_time"] is True
    assert len(by_key[("dir", "/tmp/wt-three")]["rounds"]) == 3
    assert by_key[("dir", "/tmp/wt-three")]["first_time"] is False
    row = next(r for r in hw_scores.combo_rows(collected, tasks, min_samples=2)
               if r["combo"] == "cheap-agent/cheap-model/high/code")
    assert row["tasks"] == 2
    assert row["first_time_share"] == 0.5
    assert row["avg_rounds"] == 2.0


def test_label_key_is_scoped_to_copy(env):
    """Одна метка label в двух копиях — две задачи, а не ложный возврат (возврат Codex,
    круг 3: метка переиспользуется между независимыми запусками)."""
    jobs = env["jobs"]
    make_job(jobs, 2, "/tmp/wt-a", label="fix-board")
    make_job(jobs, 1, "/tmp/wt-b", label="fix-board")
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    tasks, excluded = hw_scores.task_rounds(collected)
    assert excluded == 0
    assert sorted((len(t["rounds"]), t["first_time"]) for t in tasks) == [(1, True), (1, True)]
    assert len({t["key"] for t in tasks}) == 2


def test_label_rounds_in_one_copy_stay_one_task(env):
    """Метка в одной копии на 3 круга — одна задача из 3 кругов (метка внутри копии
    по-прежнему склеивает круги)."""
    jobs = env["jobs"]
    for seq in (3, 2, 1):
        make_job(jobs, seq, "/tmp/wt-l3", label="fix-board")
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    tasks, excluded = hw_scores.task_rounds(collected)
    assert excluded == 0
    assert [len(t["rounds"]) for t in tasks] == [3]
    assert tasks[0]["first_time"] is False


def test_branch_key_splits_tasks_in_one_copy(env):
    """Без task_id/label задачи одной копии различаются по ветке (возврат Codex, круг 3:
    раньше склеивались в один ложный возврат)."""
    jobs = env["jobs"]
    make_job(jobs, 2, "/tmp/wt-br", branch="feat/x")
    make_job(jobs, 1, "/tmp/wt-br", branch="feat/y")
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    tasks, excluded = hw_scores.task_rounds(collected)
    assert excluded == 0
    assert sorted((len(t["rounds"]), t["first_time"]) for t in tasks) == [(1, True), (1, True)]
    assert len({t["key"] for t in tasks}) == 2


def test_plain_jobs_excluded_when_copy_has_branches_or_labels(env):
    """В копии есть ветки/метки и запуски без всех ключей — «неизвестная ветка»:
    исключены из «с первого раза», счётчики в шапке по заданиям и по копиям."""
    jobs = env["jobs"]
    make_job(jobs, 3, "/tmp/wt-mix", branch="feat/x")
    make_job(jobs, 2, "/tmp/wt-mix", branch="feat/y")
    make_job(jobs, 1, "/tmp/wt-mix")                     # без ветки/метки/task_id — исключён
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    tasks, excluded = hw_scores.task_rounds(collected)
    assert excluded == 1 and excluded.jobs == 1
    assert sorted((len(t["rounds"]), t["first_time"]) for t in tasks) == [(1, True), (1, True)]
    data = hw_scores.build_report_data(collected, [], scoring(), days=14, now=NOW, money={})
    assert data["excluded_copies"] == 1 and data["excluded_jobs"] == 1
    text = hw_scores.render_report(data)
    assert "запусков без task_id/label/ветки в копиях с несколькими задачами — 1" in text
    assert "таких копий — 1" in text


def test_first_time_needs_single_ok_implementation(env):
    jobs = env["jobs"]
    make_job(jobs, 1, "/tmp/wt-ok")
    make_job(jobs, 2, "/tmp/wt-fail-once", status="failed")
    make_job(jobs, 3, "/tmp/wt-fail-once")  # возврат сдался: first_time уже не «с первого раза»
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    tasks, _excluded = hw_scores.task_rounds(collected)
    by_key = {t["key"]: t for t in tasks}
    assert by_key[("dir", "/tmp/wt-ok")]["first_time"] is True
    assert by_key[("dir", "/tmp/wt-fail-once")]["first_time"] is False


def test_review_and_old_jobs_are_not_tasks(env):
    jobs = env["jobs"]
    make_job(jobs, 1, "/tmp/wt-rev", mode="review", task_type="review")   # review — не круг
    make_job(jobs, 2, workdir=None)                                       # старое задание без workdir
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    assert hw_scores.task_rounds(collected) == ([], 0)
    assert len(collected) == 2  # в таблице связок оба есть, в кругах — нет


# --- сортировка и «мало данных» ------------------------------------------------------------------


def test_rows_sort_first_time_then_ok_then_median(env):
    """Порядок: доля «с первого раза» (без данных — ниже всех), затем «без сбоя», затем
    медиана минут; столбца «эфф.» больше нет."""
    jobs = env["jobs"]
    make_job(jobs, 1, "/tmp/wt-a1", agent="good-agent", model="good-model", elapsed_s=3600)
    make_job(jobs, 2, "/tmp/wt-a2", agent="good-agent", model="good-model", elapsed_s=3600)
    make_job(jobs, 3, "/tmp/wt-b1", elapsed_s=1800)                 # 2 задачи: одна с возвратом
    make_job(jobs, 4, "/tmp/wt-b2", elapsed_s=1800)
    make_job(jobs, 5, "/tmp/wt-b2", status="failed", elapsed_s=1800)
    for seq in range(6, 9):                                         # без workdir: задач нет
        make_job(jobs, seq, None, agent="paid-agent", model="paid-model",
                 status="failed" if seq == 6 else "ok", elapsed_s=900)
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    rows = hw_scores.combo_rows(collected, hw_scores.task_rounds(collected)[0], min_samples=2)
    assert [r["combo"] for r in rows] == [
        "good-agent/good-model/high/code",       # с первого раза 100%
        "cheap-agent/cheap-model/high/code",     # с первого раза 50%
        "paid-agent/paid-model/high/code",       # данных кругов нет — ниже всех
    ]
    assert all("efficiency" not in r for r in rows)

    # при равной доле «с первого раза» решает «без сбоя», затем медиана минут
    fast = {"combo": "fast/one/high/code", "agent": "fast", "model": "one", "effort": "high",
            "task_type": "code", "jobs": 2, "tasks": 2, "ok_share": 1.0,
            "ok_counts": [2, 2], "first_time_share": 1.0, "first_time_counts": [2, 2],
            "avg_rounds": 1.0, "median_min": 30.0, "evaluable": None, "merged_share": None,
            "low_data": False}
    slow = {**fast, "combo": "slow/two/high/code", "agent": "slow", "model": "two",
            "median_min": 60.0}
    shaky = {**fast, "combo": "shaky/three/high/code", "agent": "shaky", "model": "three",
             "ok_share": 0.5, "ok_counts": [1, 2], "first_time_share": 1.0,
             "first_time_counts": [1, 1], "jobs": 2, "tasks": 1, "avg_rounds": 1.0}
    ordered = sorted([slow, shaky, fast], key=hw_scores._row_sort_key)
    assert [r["combo"] for r in ordered] == ["fast/one/high/code",      # ok 1.0, медиана меньше
                                             "slow/two/high/code",      # ok 1.0, медиана больше
                                             "shaky/three/high/code"]   # та же first, ok ниже


def test_low_data_separate_from_main_rows(env):
    jobs = env["jobs"]
    for seq in range(2):
        make_job(jobs, seq, f"/tmp/wt-a{seq}")
    make_job(jobs, 9, "/tmp/wt-single", agent="good-agent", model="good-model")
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    data = hw_scores.build_report_data(collected, [], scoring(), days=14, now=NOW, money={})
    rows = data["types"]["code"]["rows"]
    good = [r for r in rows if not r["low_data"]]
    low = [r for r in rows if r["low_data"]]
    assert [r["combo"] for r in good] == ["cheap-agent/cheap-model/high/code"]
    assert [r["combo"] for r in low] == ["good-agent/good-model/high/code"]
    text = hw_scores.render_report(data)
    assert "Мало данных (меньше 2 запусков): good-agent/good-model/high/code (запусков: 1)." in text


# --- предложение стека ---------------------------------------------------------------------------


def test_proposal_only_on_significant_win(env):
    jobs = env["jobs"]
    for seq in range(3):  # хорошая связка: всегда ок, вдвое быстрее
        make_job(jobs, seq, f"/tmp/wt-p{seq}", agent="good-agent", model="good-model", elapsed_s=600)
    for seq in range(3, 6):  # ступень лестницы: с первого раза 2/3
        make_job(jobs, seq, f"/tmp/wt-q{seq}", status="failed" if seq == 3 else "ok", elapsed_s=1800)
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    data = hw_scores.build_report_data(
        collected, [], scoring(), days=14, now=NOW, money={},
        current_picks={"code": {"pick": ("cheap-agent", "cheap-model", "high"), "why": None}})
    proposal = data["types"]["code"]["proposal"]
    assert proposal["best"] == "good-agent/good-model/high/code"
    assert proposal["current"] == "cheap-agent/cheap-model/high/code"
    assert proposal["current_model"] == "cheap-model"
    assert proposal["suggest"] is True
    assert "100% против 67%" in proposal["reason"]
    assert "задач" in proposal["reason"]
    text = hw_scores.render_report(data)
    assert "Предлагается поменять: cheap-agent/cheap-model/high/code → good-agent/good-model/high/code" in text

    # тот же расклад без значимого выигрыша (разница доли < 10 п.п.) — предложения нет
    close_rows = [
        {"combo": "good-agent/good-model/high/code", "agent": "good-agent", "model": "good-model",
         "effort": "high", "task_type": "code", "jobs": 6, "tasks": 6,
         "ok_share": 0.9, "ok_counts": [5, 6], "first_time_share": 0.85,
         "first_time_counts": [5, 6], "avg_rounds": 1.0, "median_min": 10.0,
         "evaluable": None, "merged_share": None, "low_data": False},
        {"combo": "cheap-agent/cheap-model/high/code", "agent": "cheap-agent", "model": "cheap-model",
         "effort": "high", "task_type": "code", "jobs": 6, "tasks": 6,
         "ok_share": 1.0, "ok_counts": [6, 6], "first_time_share": 0.8,
         "first_time_counts": [4, 5], "avg_rounds": 1.0, "median_min": 10.0,
         "evaluable": None, "merged_share": None, "low_data": False},
    ]
    proposal = hw_scores.stack_proposal(close_rows,
                                        ("cheap-agent", "cheap-model", "high"), {}, min_samples=2)
    assert proposal["suggest"] is False


def test_no_proposal_without_task_samples(env):
    """Старые запуски без workdir: задач нет — предложения нет, строка говорит почему."""
    jobs = env["jobs"]
    for seq in range(3):
        make_job(jobs, seq, None, agent="good-agent", model="good-model")
        make_job(jobs, seq + 3, None, status="failed" if seq == 0 else "ok")
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    data = hw_scores.build_report_data(
        collected, [], scoring(), days=14, now=NOW, money={},
        current_picks={"code": {"pick": ("cheap-agent", "cheap-model", "high"), "why": None}})
    proposal = data["types"]["code"]["proposal"]
    assert proposal["best"] is None
    assert proposal["suggest"] is False
    assert "задач" in proposal["why"]
    text = hw_scores.render_report(data)
    assert "Стек: предложения нет" in text

def test_best_requires_known_level(env):
    """Связка без известного уровня («-») не кандидат, даже с задачами."""
    jobs = env["jobs"]
    for seq in range(3):
        make_job(jobs, seq, f"/tmp/wt-l{seq}", effort="-")
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    data = hw_scores.build_report_data(
        collected, [], scoring(), days=14, now=NOW, money={},
        current_picks={"code": {"pick": None, "why": None}})
    proposal = data["types"]["code"]["proposal"]
    assert proposal["best"] is None
    assert "уровень" in proposal["why"]


def test_propose_threshold_exact_fraction():
    """7/10 против 6/10 — ровно 10 п.п.: смена предлагается (float 0.7−0.6 < 0.1 — не должен)."""
    def make(combo, agent, model, first, ok):
        return {"combo": combo, "agent": agent, "model": model, "effort": "high",
                "task_type": "code", "jobs": 10, "tasks": 10,
                "ok_share": ok / 10, "ok_counts": [ok, 10],
                "first_time_share": first / 10, "first_time_counts": [first, 10],
                "avg_rounds": 1.0, "median_min": 10.0, "evaluable": None,
                "merged_share": None, "low_data": False}

    rows = [make("good-agent/good-model/high/code", "good-agent", "good-model", 7, 7),
            make("cheap-agent/cheap-model/high/code", "cheap-agent", "cheap-model", 6, 6)]
    proposal = hw_scores.stack_proposal(rows,
                                        ("cheap-agent", "cheap-model", "high"), {}, min_samples=2)
    assert proposal["suggest"] is True
    assert "(n 10 задач против 10 задач)" in proposal["reason"]


def test_reason_labels_runs_when_only_run_counts():
    """Метрика «без сбоя» — подпись n «запусков», не «задач»: у текущей связки кругов нет."""

    def make(combo, agent, model, first, ok):
        return {"combo": combo, "agent": agent, "model": model, "effort": "high",
                "task_type": "code", "jobs": 10, "tasks": 0 if first is None else 10,
                "ok_share": ok / 10, "ok_counts": [ok, 10],
                "first_time_share": None if first is None else first / 10,
                "first_time_counts": None if first is None else [first, 10],
                "avg_rounds": None if first is None else 1.0, "median_min": 10.0,
                "evaluable": None, "merged_share": None, "low_data": False}

    rows = [make("good-agent/good-model/high/code", "good-agent", "good-model", 7, 9),
            make("cheap-agent/cheap-model/high/code", "cheap-agent", "cheap-model", None, 6)]
    proposal = hw_scores.stack_proposal(rows,
                                        ("cheap-agent", "cheap-model", "high"), {}, min_samples=2)
    assert proposal["suggest"] is True
    assert "без сбоя 90% против 60%" in proposal["reason"]
    assert "(n 10 запусков против 10 запусков)" in proposal["reason"]
    assert "задач" not in proposal["reason"]


def test_proposal_never_suggests_paid_model(env):
    jobs = env["jobs"]
    for seq in range(3):  # платная связка формально лучшая
        make_job(jobs, seq, f"/tmp/wt-x{seq}", agent="paid-agent", model="paid-model", elapsed_s=300)
    for seq in range(3, 6):  # дешёвая — хуже
        make_job(jobs, seq, f"/tmp/wt-y{seq}", status="failed" if seq == 3 else "ok", elapsed_s=1800)
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    money = hw_scores._money_map()
    assert money["paid-agent"]["models"]["paid-model"] == "paid"  # roster cost paid
    proposal = hw_scores.stack_proposal(
        hw_scores.combo_rows(collected, hw_scores.task_rounds(collected)[0], min_samples=2),
        ("cheap-agent", "cheap-model", "high"), money, min_samples=2)
    assert proposal["best"] == "cheap-agent/cheap-model/high/code"
    assert proposal["suggest"] is False  # платная не «лучшая», менять на неё нельзя


def test_current_step_is_suggest_choice_not_ladder_head(env):
    """«Первая ступень сейчас» — то, что выбирает hw-run suggest по тем же записям
    оценок и порогу (возврат Codex, круг 3): первой ступени лестницы не везёт —
    suggest берёт следующую, отчёт называет её же, не ladder[0]."""
    for _ in range(3):  # cheap-model/max/code: одни возвраты — оценка 0 < порога 0.7
        hw_scores.append_record({"kind": "verdict", "ts": NOW, "agent": "cheap-agent",
                                 "model": "cheap-model", "effort": "max", "task_type": "code",
                                 "verdict": "return"})
    jobs = env["jobs"]
    for seq in range(3):
        make_job(jobs, seq, f"/tmp/wt-s{seq}")
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    chosen, _reason = hw_scores.suggest_choice("code")
    assert chosen == ("good-agent", "good-model", "high")   # не ladder[0] = cheap-model
    picks = hw_scores._current_first_steps(scoring(), hw_scores.TASK_TYPES)
    assert picks["code"]["pick"] == chosen
    data = hw_scores.build_report_data(collected, [], scoring(), days=14, now=NOW, money={},
                                       current_picks=picks)
    assert data["types"]["code"]["proposal"]["current_pick"] == ["good-agent", "good-model", "high"]
    text = hw_scores.render_report(data)
    assert "первая ступень сейчас (выбор suggest) — good-agent/good-model/high" in text
    buffer = []
    hw_scores.cmd_suggest("code", out=buffer.append)   # и ровно то печатает сам suggest
    assert "агент=good-agent модель=good-model уровень=high" in buffer[0]


def test_current_fields_from_suggest_in_all_types(env):
    """Круг 4: ВСЕ поля «текущий выбор» JSON (current_model, current_agent,
    current_effort) согласованы с одним результатом suggest_choice по каждому виду
    работы с предложением (code, large): подменённые оценки — у первой ступени
    лестницы одни возвраты, suggest уходит на следующую, отчёт называет её во всех
    полях, а не первую ступень лестницы."""
    (env["tmp"] / "roster.yaml").write_text(
        ROSTER.replace("    code: [cheap-model, good-model]",
                       "    code: [cheap-model, good-model]"
                       "\n    large: [cheap-model, good-model]"), encoding="utf-8")
    for task_type in ("code", "large"):  # первой ступени лестницы не везёт
        for _ in range(3):
            hw_scores.append_record({"kind": "verdict", "ts": NOW, "agent": "cheap-agent",
                                     "model": "cheap-model", "effort": "max",
                                     "task_type": task_type, "verdict": "return"})
    jobs = env["jobs"]
    for seq in range(3):
        make_job(jobs, seq, f"/tmp/wt-c{seq}")
        make_job(jobs, seq + 3, f"/tmp/wt-l{seq}", task_type="large")
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    sc = scoring()
    picks = hw_scores._current_first_steps(sc, hw_scores.TASK_TYPES)
    chosen = ("good-agent", "good-model", "high")   # не первая ступень (cheap-model)
    assert picks["code"]["pick"] == chosen
    assert picks["large"]["pick"] == chosen
    data = hw_scores.build_report_data(collected, [], sc, days=14, now=NOW, money={},
                                       current_picks=picks)
    for task_type in ("code", "large"):
        block = data["types"][task_type]
        assert block["current_step"]["pick"] == list(chosen)
        proposal = block["proposal"]
        assert proposal["current_pick"] == list(chosen)
        assert proposal["current_model"] == chosen[1]
        assert proposal["current_agent"] == chosen[0]
        assert proposal["current_effort"] == chosen[2]
    text = hw_scores.render_report(data)
    assert text.count("выбор suggest) — good-agent/good-model/high") >= 2


def test_no_ladder_head_in_report_source():
    """Круг 4: первая ступень лестницы в коде отчёта не используется нигде —
    grep-тест по исходнику hw_scores.py."""
    source = Path(hw_scores.__file__).read_text(encoding="utf-8")
    assert "ladder[0]" not in source


def test_current_step_refusal_line_for_check(env):
    """suggest ничего не выбрал — строка «suggest не выбрал (почему)»: в тестовом scoring
    нет лестницы для check; отчёт не падает."""
    jobs = env["jobs"]
    make_job(jobs, 1, "/tmp/wt-chk", mode="check", task_type="check")
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    picks = hw_scores._current_first_steps(scoring(), hw_scores.TASK_TYPES)
    assert picks["check"]["pick"] is None and "нет моделей" in picks["check"]["why"]
    data = hw_scores.build_report_data(collected, [], scoring(), days=14, now=NOW, money={},
                                       current_picks=picks)
    text = hw_scores.render_report(data)
    assert "Первая ступень сейчас: suggest не выбрал" in text
    assert "нет моделей для типа check" in text


def test_step_line_shown_when_no_best(env):
    """«Стек: предложения нет» — текущая ступень всё равно названа: сверка отчёта с
    suggest возможна и без лучшей связки (живой случай large из возврата Codex)."""
    jobs = env["jobs"]
    for seq in range(3):
        make_job(jobs, seq, None, task_type="large")   # без workdir: задач нет, best None
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    data = hw_scores.build_report_data(
        collected, [], scoring(), days=14, now=NOW, money={},
        current_picks={"large": {"pick": ("good-agent", "good-model", "high"), "why": None}})
    text = hw_scores.render_report(data)
    assert "Стек: предложения нет" in text
    assert "Первая ступень сейчас (выбор suggest) — good-agent/good-model/high." in text


def test_money_map_uses_cli_runtime(env):
    """Платность из реестра проверяется по cli агента (hw_run.cli), не по provider."""
    money = hw_scores._money_map()
    assert money["paid-agent"]["cost"] == "paid"
    assert money["paid-agent"]["models"]["paid-model"] == "paid"
    assert money["cheap-agent"]["models"]["cheap-model"] == "ok"
    # cost агента дешёвый, но paid_runtimes [pi] реестра при cli pi — платная
    assert money["cli-agent"]["cost"] == "cheap"
    assert money["cli-agent"]["models"]["cli-model"] == "paid"


def test_proposal_never_suggests_registry_paid(env):
    jobs = env["jobs"]
    for seq in range(3):  # лучшая по числам связка — платная по paid_runtimes реестра
        make_job(jobs, seq, f"/tmp/wt-r{seq}", agent="cli-agent", model="cli-model", elapsed_s=300)
    for seq in range(3, 6):  # дешёвая — хуже
        make_job(jobs, seq, f"/tmp/wt-s{seq}", status="failed" if seq == 3 else "ok", elapsed_s=1800)
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    money = hw_scores._money_map()
    proposal = hw_scores.stack_proposal(
        hw_scores.combo_rows(collected, hw_scores.task_rounds(collected)[0], min_samples=2),
        ("cheap-agent", "cheap-model", "high"), money, min_samples=2)
    assert proposal["best"] == "cheap-agent/cheap-model/high/code"
    assert proposal["suggest"] is False


# --- уровни ---------------------------------------------------------------------------------------


def test_level_proposal_when_efforts_differ(env):
    jobs = env["jobs"]
    for seq in range(3):  # high: всё хорошо
        make_job(jobs, seq, f"/tmp/wt-h{seq}", effort="high")
    for seq in range(3, 6):  # max: с первого раза хуже
        make_job(jobs, seq, f"/tmp/wt-m{seq}", effort="max",
                 status="failed" if seq in (3, 4) else "ok", elapsed_s=900)
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    rows = hw_scores.combo_rows(collected, hw_scores.task_rounds(collected)[0], min_samples=2)
    levels = hw_scores.level_proposals(rows, {}, min_samples=2)
    assert len(levels) == 1
    assert levels[0]["model"] == "cheap-model"
    assert levels[0]["prefer"] == "high" and levels[0]["avoid"] == "max"
    text = hw_scores.render_report(
        hw_scores.build_report_data(collected, [], scoring(), days=14, now=NOW, money={}))
    assert "Уровень: у cheap-agent/cheap-model на code лучше high" in text
    # подпись n задачами для обеих связок
    assert "100% против 33% (n 3 задач против 3 задач)" in text


# --- сравнение периодов ---------------------------------------------------------------------------


def test_period_comparison(env):
    jobs = env["jobs"]
    for seq in range(0, 6):   # прошлый период (7,1–7,6 дней назад, строго за границей): 2 сбоя из 3
        make_job(jobs, 169 + seq, f"/tmp/wt-prev{seq}",
                 status="failed" if seq in (0, 1) else "ok", elapsed_s=3600)
    for seq in range(0, 6):   # текущий (0–7 дней): всё ок и быстрее
        make_job(jobs, 24 + seq, f"/tmp/wt-cur{seq}", elapsed_s=1800)
    current = hw_scores.collect_job_results(root=jobs, days=7, now=NOW)
    previous = [j for j in hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
                if j["ts"] < NOW - 7 * 86_400]
    data = hw_scores.build_report_data(current, previous, scoring(), days=7, now=NOW, money={})
    comparison = data["types"]["code"]["comparison"]
    assert comparison["previous"]["jobs"] == 6
    assert comparison["current"]["jobs"] == 6
    assert comparison["current"]["ok_share"] > comparison["previous"]["ok_share"]
    assert comparison["current"]["median_min"] < comparison["previous"]["median_min"]
    text = hw_scores.render_report(data)
    assert "Сравнение с прошлым периодом: без сбоя 67% → 100% (выше)" in text
    assert "(ниже)" in text


# --- принятие из PR -------------------------------------------------------------------------------


class FakeGh:
    """Подменённый gh: mergedAt на 3 часа позже второго задания ветки."""

    def __init__(self, branches, fail=False):
        self.branches = branches
        self.fail = fail
        self.calls: list[str] = []

    def __call__(self, url):
        self.calls.append(url)
        if self.fail:
            raise RuntimeError("gh offline")
        return [{"headRefName": branch, "mergedAt": "2027-01-15T06:00:00Z", "number": 1}
                for branch in self.branches]


def _workdir_origin_stub(url_by_dir):
    return lambda workdir: url_by_dir.get(workdir)


def test_with_prs_merged_and_not_merged(env):
    jobs = env["jobs"]
    wt = env["tmp"] / "wt-pr"
    wt.mkdir()
    first = make_job(jobs, 10, str(wt), branch="feat/a")   # возврат: не последнее до merge
    second = make_job(jobs, 4, str(wt), branch="feat/a")    # последнее задание ветки до merge
    other = make_job(jobs, 5, str(wt), branch="feat/b")    # ветки нет среди merged
    gh = FakeGh(["feat/a"])
    marks, pr_mode = hw_scores.acceptance_marks(
        hw_scores.collect_job_results(root=jobs, days=14, now=NOW), root=jobs,
        git_remote=_workdir_origin_stub({str(wt): "https://example.com/org/repo.git"}), gh_runner=gh)
    assert gh.calls == ["https://example.com/org/repo.git"]  # ОДИН вызов на репозиторий
    assert pr_mode == "ok"
    assert marks.get(first) != "pr"
    assert marks.get(second) == "pr"
    assert other not in marks


def test_receipt_counts_without_gh(env):
    jobs = env["jobs"]
    wt = env["tmp"] / "wt-rec"
    wt.mkdir()
    job = make_job(jobs, 5, str(wt), branch="feat/c")
    (jobs / job / "acceptance.json").write_text("{}", encoding="utf-8")
    make_job(jobs, 6, str(wt), branch="feat/d")  # без квитанции и без gh
    marks, pr_mode = hw_scores.acceptance_marks(
        hw_scores.collect_job_results(root=jobs, days=14, now=NOW), root=jobs,
        git_remote=_workdir_origin_stub({str(wt): "https://example.com/org/repo.git"}))
    assert pr_mode == "receipts"
    assert marks == {job: "receipt"}


def test_gh_failure_drops_column_without_crash(env):
    jobs = env["jobs"]
    wt = env["tmp"] / "wt-off"
    wt.mkdir()
    make_job(jobs, 5, str(wt), branch="feat/e")
    gh = FakeGh([], fail=True)
    marks, pr_mode = hw_scores.acceptance_marks(
        hw_scores.collect_job_results(root=jobs, days=14, now=NOW), root=jobs,
        git_remote=_workdir_origin_stub({str(wt): "https://example.com/org/repo.git"}), gh_runner=gh)
    assert pr_mode == "failed"
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    data = hw_scores.build_report_data(collected, [], scoring(), marks=marks,
                                       pr_mode=pr_mode, days=14, now=NOW, money={})
    text = hw_scores.render_report(data)
    assert "«влито» в этот раз не посчитано" in text
    assert "| влито |" not in text


def test_vanished_workdir_skips_gh_call(env):
    jobs = env["jobs"]
    make_job(jobs, 5, str(env["tmp"] / "vanished"), branch="feat/f")  # папка не создавалась
    gh = FakeGh(["feat/f"])
    marks, pr_mode = hw_scores.acceptance_marks(
        hw_scores.collect_job_results(root=jobs, days=14, now=NOW), root=jobs,
        git_remote=_workdir_origin_stub({}), gh_runner=gh)
    assert gh.calls == []
    assert pr_mode == "off"


# --- шапка, json, старый stats -------------------------------------------------------------------


def test_report_header_totals(env):
    jobs = env["jobs"]
    for seq in range(4):
        make_job(jobs, seq, f"/tmp/wt-t{seq}", status="failed" if seq == 0 else "ok", elapsed_s=1800)
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    data = hw_scores.build_report_data(collected, [], scoring(), days=14, now=NOW, money={})
    assert data["totals"]["jobs"] == 4
    assert data["totals"]["hours"] == 2.0
    assert data["totals"]["failure_share"] == 0.25
    text = hw_scores.render_report(data)
    assert "Запусков: 4; время исполнителей: 2.0 ч; сбоев: 25%." in text
    assert "| связка | запусков | без сбоя | с первого раза | кругов | медиана, мин |" in text
    assert "эфф." not in text


def test_json_schema(env, capsys, monkeypatch):
    jobs = env["jobs"]
    wt = env["tmp"] / "wt-jx"
    wt.mkdir()
    for seq in range(3):
        make_job(jobs, seq, f"/tmp/wt-j{seq}")
    make_job(jobs, 5, str(wt), branch="feat/j")
    monkeypatch.setattr(hw_scores, "_workdir_origin", lambda workdir: "https://example.com/org/repo.git")
    monkeypatch.setattr(hw_scores, "default_gh_runner", lambda url: [])
    hw_scores.cmd_report(days=14, as_json=True, with_prs=True, now=NOW)
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"days", "period", "totals", "pr_mode", "types", "excluded_copies",
                         "excluded_jobs"}
    assert data["days"] == 14
    assert data["pr_mode"] == "ok"
    assert isinstance(data["excluded_copies"], int)
    code = data["types"]["code"]
    assert {"rows", "comparison", "proposal", "levels"} <= set(code)
    row = code["rows"][0]
    assert {"combo", "jobs", "tasks", "ok_share", "ok_counts", "first_time_share",
            "first_time_counts", "avg_rounds",
            "median_min", "evaluable", "merged_share", "low_data"} <= set(row)
    assert "efficiency" not in row
    assert {"best", "best_model", "current", "current_model", "current_agent",
            "current_effort", "current_pick", "cheap_pool",
            "suggest", "reason", "why"} <= set(code["proposal"])
    assert isinstance(code["levels"], list)
    assert all({"agent", "model", "prefer", "avoid", "metric", "prefer_share",
                "avoid_share", "prefer_n", "avoid_n", "unit"} <= set(level)
               for level in code["levels"])
    # первая ступень — то, что выбирает suggest (записей нет: «мало данных» — первая
    # ступень лестницы; для code берётся default_effort_level = high, не max)
    assert code["proposal"]["current_pick"] == ["cheap-agent", "cheap-model", "high"]


def test_accepted_work_is_opt_in_and_does_not_change_legacy_fields(env, capsys):
    until = "2026-01-03T09:00:00Z"
    common = ["stats", "--report", "--json"]
    assert hw_run.main([*common, "--accepted-work", "--until", until]) == 0
    candidate = json.loads(capsys.readouterr().out)
    accepted = candidate.pop("accepted_work")
    assert accepted["started"] == 0
    assert accepted["accepted_per_observation_day"] is None
    assert accepted["usage_per_accepted_task"] is None
    hw_scores.cmd_report(as_json=True, now=hw_scores._pr_epoch(until))
    assert candidate == json.loads(capsys.readouterr().out)


def test_accepted_work_shares_pr_lookup_but_not_legacy_branch_guess(env, capsys, monkeypatch):
    wt = env["tmp"] / "wt-jx"
    wt.mkdir()
    wanted = make_job(env["jobs"], 3, str(wt), branch="feat/shared", task_id="actual")
    later = make_job(env["jobs"], 2, str(wt), branch="feat/shared", task_id="not-merged")
    for job, head in [(wanted, "2" * 40), (later, "3" * 40)]:
        path = env["jobs"] / job / "result.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "repo": "demo", "head_start": "1" * 40,
                                    "head_end": head, "started_at": hw_scores._job_epoch(job)}))
    merged = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 3600))
    calls = []

    def github(url, *, exact=False):
        calls.append((url, exact))
        return [{"number": 7, "state": "MERGED", "baseRefName": "main", "headRefName": "feat/shared",
                 "mergedAt": merged, "headRefOid": "2" * 40}]

    monkeypatch.setattr(hw_scores, "_workdir_origin", lambda _: "org/demo")
    monkeypatch.setattr(hw_scores, "default_gh_runner", github)
    hw_scores.cmd_report(as_json=True, with_prs=True, accepted_work=True, now=NOW)
    data = json.loads(capsys.readouterr().out)
    section = data.pop("accepted_work")
    assert section["accepted"] is None
    assert section["verified_merges"]["merged_tasks"] == 1
    assert all(t["acceptance"] is None for t in section["tasks"])
    assert section["tasks"][0]["verified_merge"]["job_id"] == wanted
    assert section["tasks"][1]["verified_merge"] is None
    rendered = hw_work_stats.render(section)
    assert "Приёмка задач: неизвестно" in rendered
    assert "Задач с проверенным слиянием в main: 1" in rendered
    hw_scores.cmd_report(as_json=True, with_prs=True, now=NOW)
    assert data == json.loads(capsys.readouterr().out)
    assert calls == [("org/demo", True), ("org/demo", False)]


@pytest.mark.parametrize("available", [True, False])
def test_accepted_work_looks_up_follow_up_worktree_outside_legacy_window(env, capsys, monkeypatch, available):
    first_dir, later_dir = (env["tmp"] / name for name in ("wt-first", "wt-later"))
    first_dir.mkdir()
    if available:
        later_dir.mkdir()
    first = make_job(env["jobs"], 4, str(first_dir), branch="feat/one", task_id="actual")
    later = make_job(env["jobs"], 2, str(later_dir), branch="feat/one", task_id="actual")
    for job, head in [(first, "2" * 40), (later, "3" * 40)]:
        path = env["jobs"] / job / "result.json"
        path.write_text(json.dumps(json.loads(path.read_text()) | {
            "repo": "demo", "head_start": "1" * 40, "head_end": head, "started_at": hw_scores._job_epoch(job)}))

    lookups, calls = [], []

    def origin(workdir):
        lookups.append(workdir)
        return "example/demo"

    def github(url, *, exact=False):
        calls.append((url, exact))
        return [{"number": 7, "state": "MERGED", "baseRefName": "main", "headRefName": "feat/one",
                 "mergedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 3600)), "headRefOid": "3" * 40}]

    monkeypatch.setattr(hw_scores, "_workdir_origin", origin)
    monkeypatch.setattr(hw_scores, "default_gh_runner", github)
    until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 3.5 * 3600))
    hw_scores.cmd_report(as_json=True, with_prs=True, accepted_work=True, now=NOW, until=until,
                         follow_up_until=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW)))
    section = json.loads(capsys.readouterr().out)["accepted_work"]
    assert section["verified_merges"]["merged_tasks"] == int(available)
    assert section["coverage"]["pr_workdirs_unobserved"] == int(not available)
    assert lookups == [str(first_dir), *([str(later_dir)] if available else [])]
    assert calls == [("example/demo", True)]


def test_cmd_report_writes_markdown_file(env, capsys, monkeypatch):
    jobs = env["jobs"]
    make_job(jobs, 1, str(env["tmp"] / "wt-file"))
    target = env["tmp"] / "report.md"
    hw_scores.cmd_report(days=14, out=str(target), now=NOW)
    assert "hw-run: отчёт за 14 дн." in target.read_text(encoding="utf-8")
    assert capsys.readouterr().out == ""


def test_old_stats_without_flags_unchanged(env, capsys):
    """Обычный stats живёт как раньше: та же таблица оценок, --days по умолчанию 30."""
    record = {
        "kind": "run", "job_id": "j1", "repo": "demo", "agent": "cheap-agent",
        "model": "cheap-model", "effort": "high", "task_type": "code", "status": "ok",
        "rc": 0, "effort_match": None, "elapsed_s": 120, "answer_chars": 10,
        "tokens": 5, "tokens_source": "reported", "tokens_per_s": 1.0,
    }
    for _ in range(5):
        hw_scores.append_record({"ts": time.time(), **record})
    hw_run.main(["stats"])
    text = capsys.readouterr().out
    assert "ключ" in text and "оценка" in text and "принято" in text
    assert "отчёт" not in text
    data = hw_scores.cmd_stats(as_json=True)  # окно сводки задач: прежнее 30
    assert data["tasks"]["days"] == 30


def test_collect_skips_broken_and_huge_jobs(env):
    jobs = env["jobs"]
    make_job(jobs, 1, "/tmp/wt-fine")
    broken = jobs / f"job-{time.strftime('%Y%m%dT%H%M%S', time.localtime(NOW - 3600))}-bad000"
    broken.mkdir()
    (broken / "result.json").write_text("{not json", encoding="utf-8")
    huge = jobs / f"job-{time.strftime('%Y%m%dT%H%M%S', time.localtime(NOW - 7200))}-big000"
    huge.mkdir()
    (huge / "result.json").write_text("x" * (hw_scores.REPORT_RESULT_LIMIT + 1), encoding="utf-8")
    collected = hw_scores.collect_job_results(root=jobs, days=14, now=NOW)
    assert [j["job_id"] for j in collected][-1].endswith("-000001")
    assert all(not j["job_id"].endswith(("bad000", "big000")) for j in collected)
