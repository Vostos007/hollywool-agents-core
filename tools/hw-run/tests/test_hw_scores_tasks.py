"""Аудит П7: сводка hw-run stats по задачам и ожиданию слота.

Задания с task_id и без, медиана и сумма waited_s по kind, топ-5 задач — только
чтение журналов (scores.jsonl и waits.jsonl), за окно --days.
"""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_scores  # noqa: E402

NOW = 1_700_000_000.0
DAY = 86_400.0


def run_record(task_id, job, *, ts=NOW - 3600, repo="repo-a", status="ok"):
    record = {"ts": ts, "kind": "run", "job_id": job, "repo": repo, "status": status}
    if task_id is not None:
        record["task_id"] = task_id
    return record


def wait_row(kind, waited_s, granted, *, ts, job="job-x", repo="repo-a"):
    return {"ts": ts, "kind": kind, "job_id": job, "repo": repo,
            "waited_s": waited_s, "granted": granted}


def iso(epoch: float) -> str:
    import datetime

    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z")


def test_counts_top_tasks_and_window():
    records = [
        run_record("audit-p7", "job-1"),
        run_record("audit-p7", "job-2"),
        run_record("board-fix", "job-3"),
        run_record(None, "job-4"),
        run_record(None, "job-5"),
        run_record("древняя-задача", "job-6", ts=NOW - 40 * DAY),  # вне окна 30 дн.
        {"ts": NOW - 3600, "kind": "run", "repo": "repo-a"},  # отказ запуска: не задание
    ]
    summary = hw_scores.compute_task_summary(records, [], days=30, now=NOW)
    assert summary["days"] == 30
    assert summary["jobs_with_task_id"] == 3
    assert summary["jobs_without_task_id"] == 2
    assert summary["top_tasks"] == [{"task_id": "audit-p7", "jobs": 2},
                                    {"task_id": "board-fix", "jobs": 1}]


def test_top_tasks_excludes_unreadable_job(monkeypatch, tmp_path):
    """#754, круг 3: задача, у которой единственный запуск — задание с нечитаемым файлом
    решения, не попадает в top_tasks: записи отфильтрованы в единой точке входа расчётов."""
    corrupt = tmp_path / "decision.json"
    corrupt.write_text("{битый demo json", encoding="utf-8")
    monkeypatch.setattr(hw_scores, "decision_path",
                        lambda job_id: corrupt if job_id == "job-bad"
                        else tmp_path / "no-such-decision.json")
    records = [run_record("audit-p7", "job-ok"), run_record("ghost-task", "job-bad")]
    summary = hw_scores.compute_task_summary(records, [], days=30, now=NOW)
    assert summary["jobs_with_task_id"] == 1
    assert summary["top_tasks"] == [{"task_id": "audit-p7", "jobs": 1}]


def test_top_five_only():
    records = [run_record(f"task-{n}", f"job-{n}") for n in range(8)]
    top = hw_scores.compute_task_summary(records, [], days=30, now=NOW)["top_tasks"]
    assert len(top) == 5
    assert all(item["jobs"] == 1 for item in top)


def test_waits_median_sum_timeouts_by_kind():
    waits = [
        wait_row("tests", 10, True, ts=iso(NOW - 3600)),
        wait_row("tests", 20, True, ts=iso(NOW - 3600)),
        wait_row("tests", 90, False, ts=iso(NOW - 3600)),
        wait_row("lane", 4, True, ts=iso(NOW - 3600)),
        wait_row("lane", 5, True, ts=iso(NOW - 40 * DAY)),  # вне окна
    ]
    waits_stat = hw_scores.compute_task_summary([], waits, days=30, now=NOW)["waits"]
    assert waits_stat["tests"] == {"n": 3, "timeouts": 1, "median_s": 20.0, "sum_s": 120}
    assert waits_stat["lane"] == {"n": 1, "timeouts": 0, "median_s": 4.0, "sum_s": 4}


def test_waits_bad_rows_skipped():
    waits = [
        {"ts": "мусор", "kind": "tests", "waited_s": 1, "granted": True},
        {"kind": "tests", "waited_s": 1, "granted": True},  # нет ts
        {"ts": iso(NOW - 3600), "kind": "tests", "waited_s": "много", "granted": True},
        wait_row("tests", 7, True, ts=iso(NOW - 3600)),
    ]
    waits_stat = hw_scores.compute_task_summary([], waits, days=30, now=NOW)["waits"]
    assert waits_stat == {"tests": {"n": 1, "timeouts": 0, "median_s": 7.0, "sum_s": 7}}


def test_repo_filter():
    records = [run_record("a", "job-1", repo="repo-a"), run_record("b", "job-2", repo="repo-b")]
    waits = [wait_row("tests", 3, True, ts=iso(NOW - 3600), repo="repo-b")]
    summary = hw_scores.compute_task_summary(records, waits, days=30, repo="repo-a", now=NOW)
    assert summary["jobs_with_task_id"] == 1
    assert summary["waits"] == {}


def test_read_waits_skips_broken_lines(tmp_path):
    path = tmp_path / "waits.jsonl"
    rows = [wait_row("tests", 1, True, ts=iso(NOW - 3600))]
    path.write_text(
        json.dumps(rows[0]) + "\n" + "{битая строка\n" + json.dumps(rows[0]) + "\n",
        encoding="utf-8",
    )
    assert hw_scores.read_waits(path) == rows + rows


def test_read_waits_missing_file(tmp_path):
    assert hw_scores.read_waits(tmp_path / "нет") == []


def test_cmd_stats_includes_tasks(monkeypatch):
    real_now = time.time()
    records = [run_record("audit-p7", "job-1", ts=real_now - 3600),
               run_record(None, "job-2", ts=real_now - 3600)]
    waits = [wait_row("tests", 8, True, ts=iso(real_now - 3600))]
    monkeypatch.setattr(hw_scores, "read_records", lambda: records)
    monkeypatch.setattr(hw_scores, "read_waits", lambda: waits)
    monkeypatch.setattr(
        hw_scores, "load_scoring",
        lambda warn=None: dict(hw_scores.DEFAULT_SCORING, ladder={}, fallback=[], target_shares={}),
    )
    data = hw_scores.cmd_stats(as_json=True, days=30)
    assert data["tasks"]["jobs_with_task_id"] == 1
    assert data["tasks"]["jobs_without_task_id"] == 1
    assert data["tasks"]["waits"]["tests"]["sum_s"] == 8
    text = hw_scores.render_stats(data)
    assert "задачи и ожидание слота" in text
    assert "audit-p7" in text
    assert "с task_id: 1" in text


def test_waits_path_follows_permit_dir(monkeypatch, tmp_path):
    """Путь чтения — константа писателя: hw_permit импортируется свежим, с env теста."""
    monkeypatch.delitem(sys.modules, "hw_permit", raising=False)
    monkeypatch.setenv("HW_PERMIT_DIR", str(tmp_path / "slots"))
    sys.path.insert(0, str(Path(hw_scores.__file__).resolve().parents[2] / "orchestration"))
    try:
        import hw_permit
    finally:
        sys.path.pop(0)
    assert hw_scores.waits_path() == tmp_path / "slots" / "waits.jsonl"
    assert hw_scores.waits_path() == hw_permit.SLOT_DIR / "waits.jsonl"


def test_waits_path_is_permit_slot_dir_even_with_temp_home(monkeypatch, tmp_path):
    """Возврат 1 Codex: путь чтения — та же константа, что у писателя (импорт, не копия
    формулы). С временным HOME без HW_PERMIT_DIR копия формулы (HOME/.local/state)
    указывала на временный каталог, а hw_permit пишет в дом учётной записи — статистика
    читала не тот файл. Путь только вычисляется, ничего не читается и не создаётся."""
    monkeypatch.delitem(sys.modules, "hw_permit", raising=False)
    monkeypatch.delenv("HW_PERMIT_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    sys.path.insert(0, str(Path(hw_scores.__file__).resolve().parents[2] / "orchestration"))
    try:
        import hw_permit
    finally:
        sys.path.pop(0)
    assert hw_scores.waits_path() == hw_permit.SLOT_DIR / "waits.jsonl"
    assert str(tmp_path) not in str(hw_scores.waits_path())


def test_read_waits_survives_broken_permit_env(monkeypatch, tmp_path):
    """Возврат 2 Codex: плохой env лимитов ронял импорт hw_permit на модуле
    (int("oops") — ValueError) и падал stats. Путь — из лёгкого модуля без побочных
    эффектов импорта: чтение даёт пустой список без исключения."""
    monkeypatch.setenv("HW_PERMIT_SLOTS_TESTS", "oops")
    monkeypatch.setenv("HW_PERMIT_DIR", str(tmp_path))  # не живой журнал
    monkeypatch.delitem(sys.modules, "hw_permit", raising=False)
    (tmp_path / "waits.jsonl").write_text('{"kind": "lane"}\n', encoding="utf-8")
    assert hw_scores.read_waits() == [{"kind": "lane"}]


def test_read_waits_and_stats_when_path_unknown(monkeypatch):
    """Возврат 2 Codex: даже сбой определения пути журнала — пустая сводка без
    исключения, в тексте stats — пометка, чтобы пустые ожидания не читались как «не ждём»."""
    monkeypatch.setitem(sys.modules, "hw_permit_paths", None)  # import даёт ImportError
    assert hw_scores.read_waits() == []
    monkeypatch.setattr(hw_scores, "read_records", lambda: [])
    monkeypatch.setattr(
        hw_scores, "load_scoring",
        lambda warn=None: dict(hw_scores.DEFAULT_SCORING, ladder={}, fallback=[], target_shares={}),
    )
    data = hw_scores.cmd_stats(as_json=True, days=30)
    assert data["tasks"]["waits_unavailable"] is True
    assert "журнал недоступен" in hw_scores.render_stats(data)


def test_light_path_formula_matches_permit(monkeypatch, tmp_path):
    """Формула в лёгком модуле — зеркало hw_permit (писатель самодостаточен:
    permit_copy.py копирует один файл к раннерам), равенство пинится при
    env-вариациях: возврат 1 Codex — дом учётной записи, а не $HOME."""
    sys.path.insert(0, str(Path(hw_scores.__file__).resolve().parents[2] / "orchestration"))
    try:
        import hw_permit_paths
    finally:
        sys.path.pop(0)
    monkeypatch.setenv("HW_PERMIT_DIR", str(tmp_path / "slots"))
    assert hw_permit_paths.slot_dir() == tmp_path / "slots"
    assert hw_scores.waits_path() == tmp_path / "slots" / "waits.jsonl"
    monkeypatch.delenv("HW_PERMIT_DIR", raising=False)
    monkeypatch.delitem(sys.modules, "hw_permit", raising=False)
    sys.path.insert(0, str(Path(hw_scores.__file__).resolve().parents[2] / "orchestration"))
    try:
        import hw_permit
    finally:
        sys.path.pop(0)
    assert hw_permit_paths.slot_dir() == hw_permit.SLOT_DIR


def test_label_groups_jobs_when_task_id_missing():
    """Возврат 1 Codex: метка — поле журнала, не задача; без task_id группы считает
    по метке."""
    records = [run_record(None, "job-1"), run_record(None, "job-2")]
    for record in records:
        record["label"] = "audit-p7"
    summary = hw_scores.compute_task_summary(records, [], days=30, now=NOW)
    assert summary["jobs_with_task_id"] == 0
    assert summary["jobs_without_task_id"] == 2
    assert summary["top_tasks"] == [{"task_id": "audit-p7", "jobs": 2}]


def test_repo_filter_matches_short_name_both_sides():
    """Возврат 1 Codex: --repo сравнивает короткое имя (последний компонент) с обеих
    сторон: owner/repo-a матчится с repo-a и в заданиях, и в ожиданиях."""
    records = [run_record("a", "job-1", repo="repo-a")]
    waits = [wait_row("tests", 3, True, ts=iso(NOW - 3600), repo="owner/repo-a")]
    for repo in ("repo-a", "owner/repo-a"):
        summary = hw_scores.compute_task_summary(records, waits, days=30, repo=repo, now=NOW)
        assert summary["jobs_with_task_id"] == 1
        assert summary["waits"]["tests"]["n"] == 1
    summary = hw_scores.compute_task_summary(records, waits, days=30, repo="repo-b", now=NOW)
    assert summary["jobs_with_task_id"] == 0
    assert summary["waits"] == {}


def test_stats_repo_filter_matches_short_name():
    scoring = dict(hw_scores.DEFAULT_SCORING, ladder={}, fallback=[], target_shares={})
    data = hw_scores.compute_stats([run_record("a", "job-1", repo="owner/repo-a")],
                                   scoring, repo="repo-a", now=NOW)
    assert data["keys"], "owner/repo-a матчится с --repo repo-a"


def test_waits_path_survives_slot_dir_failure(monkeypatch):
    """Возврат 3 Codex: сбой NSS в slot_dir() — пустая сводка, не исключение."""
    sys.path.insert(0, str(Path(hw_scores.__file__).resolve().parents[2] / "orchestration"))
    import hw_permit_paths

    def nss(*_a, **_k):
        raise OSError("NSS I/O error")
    monkeypatch.setattr(hw_permit_paths, "slot_dir", nss)
    assert hw_scores.waits_path() is None
    assert hw_scores.read_waits() == []


def test_read_waits_fifo_does_not_block(tmp_path):
    """Возврат 3 Codex: FIFO на месте журнала не вешает stats (ждал EOF)."""
    import os
    fifo = tmp_path / "waits.jsonl"
    os.mkfifo(fifo)
    started = time.monotonic()
    assert hw_scores.read_waits(fifo) == []
    assert time.monotonic() - started < 1.0


def test_read_waits_symlink_is_not_followed(tmp_path):
    real = tmp_path / "real.jsonl"
    real.write_text('{"kind": "lane"}\n', encoding="utf-8")
    link = tmp_path / "waits.jsonl"
    link.symlink_to(real)
    assert hw_scores.read_waits(link) == []
    assert hw_scores.read_waits(real) == [{"kind": "lane"}]
