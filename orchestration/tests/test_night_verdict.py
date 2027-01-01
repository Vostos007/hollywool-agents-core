"""night_verdict: утренняя строка итога ночи (задача #806, круг 2 — ревью Astra).

Только внешнее поведение: подменная _run (gh и systemctl не вызываются),
подменное время now, свой домашний каталог для night.json, подменной orca
(файл-заглушка на PATH) для доставки и замок стока в tmp.
"""
import base64
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))

import night_verdict as nv  # noqa: E402

PARIS = ZoneInfo("Europe/Paris")
UTC = timezone.utc
AGENTS = "Vostos007/hollywool-agents"
SHOPWARE = "Vostos007/shopware"
RU = "Vostos007/hollywool-ru"
SHA = "a" * 40

NOW = datetime(2026, 12, 11, 7, 9, tzinfo=PARIS)   # 07:09 — ночь «сегодня»
KEY = "2026-12-11"
START = datetime(2026, 12, 10, 23, 0, tzinfo=PARIS)  # 22:00Z
END = datetime(2026, 12, 11, 7, 0, tzinfo=PARIS)     # 06:00Z
# то же окно в ISO UTC — так выглядит фильтр created= в запросе запусков
WINDOW_ISO = "2026-12-10T22:00:00Z..2026-12-11T06:00:00Z"

IN_WINDOW_AT = "2026-12-11T00:01:30Z"               # 01:30 Paris — внутри окна
LATER_IN_WINDOW_AT = "2026-12-11T02:00:00Z"
AFTER_WINDOW_AT = "2026-12-11T09:12:43Z"            # 10:12 Paris — утро
BEFORE_WINDOW_AT = "2026-12-10T21:30:00Z"           # 22:30 Paris — до окна

# started_at ночи в night.json: в окне и просроченный
STARTED_IN_WINDOW = "2026-12-11T03:30:00+00:00"
STARTED_STALE = "2026-12-09T12:00:00+00:00"
MTIME_FRESH = datetime(2026, 12, 11, 4, 50, tzinfo=UTC)
MTIME_STALE = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def systemctl_show(active="inactive", result="success",
                   started="Fri 2026-12-11 00:30:00 CET",
                   exited="Fri 2026-12-11 06:12:00 CET",
                   main_code="1", main_status="0"):
    """Ответ `systemctl --user show hw-run-night.service`, шесть свойств:
    ExecMainCode systemd печатает числом (живой вывод хоста, systemd 257:
    ExecMainCode=1 = CLD_EXITED), ExecMainStatus — код выхода процесса."""
    return (f"ActiveState={active}\nResult={result}\n"
            f"ExecMainStartTimestamp={started}\n"
            f"ExecMainExitTimestamp={exited}\n"
            f"ExecMainCode={main_code}\nExecMainStatus={main_status}\n")


SYSTEMCTL_GREEN = systemctl_show()
SYSTEMCTL_RUNNING = systemctl_show(active="active", exited="")
SYSTEMCTL_EXIT_CODE = systemctl_show(result="exit-code")
SYSTEMCTL_FAILED = systemctl_show(result="failed")
# дневной перезапуск: юнит шёл днём накануне и вышел — ночного запуска нет
SYSTEMCTL_DAYTIME = systemctl_show(started="Thu 2026-12-10 09:00:00 CET",
                                    exited="Thu 2026-12-10 09:07:00 CET")
SYSTEMCTL_NO_START = ("ActiveState=inactive\nResult=success\n"
                      "ExecMainStartTimestamp=\nExecMainExitTimestamp=\n"
                      "ExecMainCode=0\nExecMainStatus=0\n")
# не запускался с загрузки: метки пусты, коды по умолчанию — живой вывод
# хоста (systemd 257) для юнита без запусков
# старый снимок без ExecMainCode/ExecMainStatus (как до круга 3)
SYSTEMCTL_NO_EXEC_PROPS = (
    "ActiveState=inactive\nResult=success\n"
    "ExecMainStartTimestamp=Fri 2026-12-11 00:30:00 CET\n"
    "ExecMainExitTimestamp=Fri 2026-12-11 06:12:00 CET\n")


@pytest.fixture(autouse=True)
def _tmp_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(nv, "_home", lambda: home)
    return home


# настоящая настройка, до подмены ниже
LIVE_COPIES = dict(nv.PUBLIC_COPIES)
LIVE_JOBS = dict(nv.REQUIRED_JOBS)


@pytest.fixture(autouse=True)
def _agents_as_nightly_repo(monkeypatch):
    """Общие тесты чтения nightly.yml берут hollywool-agents как пример репо с ночным
    прогоном. Настоящую настройку (открытая копия) проверяют тесты test_public_copy_*."""
    monkeypatch.setattr(nv, "PUBLIC_COPIES", {})
    monkeypatch.setattr(nv, "REQUIRED_JOBS", {
        AGENTS: ("window-check", "full-suite (1/2)", "full-suite (2/2)"), **nv.REQUIRED_JOBS})


# --- данные и подменной _run ------------------------------------------------------------------------


def gh_run(repo, run_id, created, status="completed", conclusion="success",
           attempt=1):
    return {"id": run_id, "head_sha": SHA, "head_branch": "main", "created_at": created, "status": status,
            "conclusion": conclusion, "run_attempt": attempt,
            "html_url": f"https://github.com/{repo}/actions/runs/{run_id}"}


def gh_job(name, conclusion, attempt=1):
    return {"name": name, "head_sha": SHA, "conclusion": conclusion, "status": "completed",
            "run_attempt": attempt}


def green_runs():
    return {repo: [gh_run(repo, run_id, IN_WINDOW_AT)]
            for repo, run_id in ((AGENTS, 101), (SHOPWARE, 102), (RU, 103))}


def green_jobs():
    return {
        101: [gh_job("window-check", "success"),
              gh_job("full-suite (1/2)", "success"),
              gh_job("full-suite (2/2)", "success")],
        102: [gh_job("route / route", "success"),
              gh_job("nightly-full", "success")],
        103: [gh_job("nightly-full", "success"), gh_job("nightly-heavy", "success")],
    }


def split_page(confs, after=None):
    """Ответ GitHub на поиск разделённых репо: {репо: текст repo-split.conf или None}."""
    return json.dumps({"data": {"viewer": {"login": nv.SPLIT_OWNER, "repositories": {
        "pageInfo": {"hasNextPage": after is not None, "endCursor": after},
        "nodes": [{"nameWithOwner": repo,
                   "object": None if text is None else {"text": text, "isTruncated": False}}
                  for repo, text in confs.items()]}}}})


def make_runner(monkeypatch, *, runs=None, jobs=None, systemctl=SYSTEMCTL_GREEN,
                runs_body=None, jobs_body=None, gh_rc=0, systemctl_rc=0):
    """Подменная _run: маршрутизатор по команде + журнал вызовов; списки
    runs/jobs режутся по страницам GH_PER_PAGE, как живой gh api."""
    calls = []
    runs = green_runs() if runs is None else runs
    jobs = green_jobs() if jobs is None else jobs

    def _page_chunk(items, page):
        return items[(page - 1) * nv.GH_PER_PAGE:page * nv.GH_PER_PAGE]

    def fake_run(argv, timeout=None):
        argv = tuple(str(a) for a in argv)
        calls.append(argv)
        if argv[:2] == ("systemctl", "--user"):
            if systemctl_rc != 0:
                return systemctl_rc, "", "systemctl: отказ"
            return 0, systemctl, ""
        if argv[:2] == ("gh", "api"):
            if gh_rc != 0:
                return gh_rc, "", "gh: отказ"
            url = argv[2]
            if url.endswith("/git/ref/heads/main"):
                return 0, json.dumps({"object": {"type": "commit", "sha": SHA}}), ""
            if url == "graphql":
                return 0, split_page({}), ""
            page = int(url.split("&page=")[1]) if "&page=" in url else 1
            if "workflows/nightly.yml/runs?" in url:
                if runs_body is not None:
                    return 0, runs_body, ""
                repo = url.removeprefix("repos/").split("/actions/")[0]
                all_runs = runs.get(repo, [])
                return 0, json.dumps(
                    {"total_count": len(all_runs),
                     "workflow_runs": _page_chunk(all_runs, page)}), ""
            if "/actions/runs/" in url and "/jobs" in url:
                if jobs_body is not None:
                    return 0, jobs_body, ""
                run_id = int(url.split("/actions/runs/")[1].split("/attempts/")[0])
                all_jobs = jobs.get(run_id, [])
                return 0, json.dumps(
                    {"total_count": len(all_jobs),
                     "jobs": _page_chunk(all_jobs, page)}), ""
        return 99, "", f"неожиданная команда: {argv}"

    monkeypatch.setattr(nv, "_run", fake_run)
    return SimpleNamespace(calls=calls)


def write_night(home: Path, result=True, started_at=STARTED_IN_WINDOW,
                repo=SHOPWARE, sha=SHA, extra_steps=()) -> Path:
    path = home / ".local" / "state" / "hw-morning" / "night.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"repo": repo, "sha": sha, "started_at": started_at, "observe": True,
            "steps": [{"step": "backup", "repo": repo, "sha": sha, "result": True},
                      {"step": "full", "repo": repo, "sha": sha, "result": result},
                      *extra_steps]}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8")
    return path


def component(data, name):
    return next(c for c in data["components"] if c["name"] == name)


# --- подменной orca для доставки --------------------------------------------------------------------


def install_orca(tmp_path, monkeypatch, *, show_rc=0, set_rc=0, comment=""):
    """Подставной orca в начале PATH: show печатает комментарий карточки,
    set переписывает его; каждая команда дописывает argv JSON-строкой в лог.
    Коды отказа show/set — параметры."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(exist_ok=True)
    state = tmp_path / "card-comment.txt"
    state.write_text(comment, encoding="utf-8")
    set_rc_file = tmp_path / "orca-set-rc"
    set_rc_file.write_text(str(set_rc), encoding="utf-8")
    log = tmp_path / "orca-argv.jsonl"
    script = bin_dir / "orca"
    script.write_text("\n".join([
        "#!/usr/bin/env python3",
        "import json, sys",
        f"with open({json.dumps(str(log))}, 'a', encoding='utf-8') as f:",
        "    f.write(json.dumps(sys.argv[1:], ensure_ascii=False) + chr(10))",
        "if sys.argv[1:3] == ['worktree', 'show']:",
        f"    comment = open({json.dumps(str(state))}, encoding='utf-8').read()",
        "    sys.stdout.write(json.dumps("
        "{'result': {'worktree': {'comment': comment}}}))",
        f"    sys.exit({show_rc})",
        "if sys.argv[1:3] == ['worktree', 'set']:",
        "    text = sys.argv[sys.argv.index('--comment') + 1]",
        f"    open({json.dumps(str(state))}, 'w', encoding='utf-8').write(text)",
        f"    sys.exit(int(open({json.dumps(str(set_rc_file))}, "
        "encoding='utf-8').read()))",
        "sys.exit(0)",
    ]) + "\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH",
                       f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return log


def orca_calls(tmp_path) -> list[list[str]]:
    log = tmp_path / "orca-argv.jsonl"
    if not log.exists():
        return []
    return [json.loads(line)
            for line in log.read_text(encoding="utf-8").splitlines()]


def orca_sink(monkeypatch, tmp_path, *, show_rc=0, set_rc=0, comment=""):
    """Регистр с orca-стоком по умолчанию, замок стока в tmp и подменной orca."""
    monkeypatch.setattr(nv.hw_duties, "load_registry",
                        lambda path=None: {"sink": {"worktree": "name:fake-wt"}})
    monkeypatch.setattr(nv.hw_duties, "sink_lock_path",
                        lambda: tmp_path / "sink.lock")
    install_orca(tmp_path, monkeypatch, show_rc=show_rc, set_rc=set_rc,
                 comment=comment)


# --- окно ночи --------------------------------------------------------------------------------------


def test_window_0709_is_tonight():
    start, end, key = nv.night_window(NOW)
    assert key == KEY
    assert start == START and end == END


def test_window_0659_is_yesterday():
    _start, end, key = nv.night_window(datetime(2026, 12, 11, 6, 59, tzinfo=PARIS))
    assert key == "2026-12-10"
    assert end == datetime(2026, 12, 10, 7, 0, tzinfo=PARIS)


def test_window_afternoon_is_tonight():
    _start, _end, key = nv.night_window(datetime(2026, 12, 11, 15, 0, tzinfo=PARIS))
    assert key == KEY


def test_window_night_of_spring_forward():
    """29.03.2026 в 02:00 Paris часы вперёд: окно 7 ч (не «минус 8 ч»);
    границы — те же 23:00 накануне (CET) и 07:00 (CEST) по стенке Парижа."""
    start, end, key = nv.night_window(datetime(2026, 3, 29, 7, 9, tzinfo=PARIS))
    assert key == "2026-03-29"
    assert start == datetime(2026, 3, 28, 23, 0, tzinfo=PARIS)
    assert end == datetime(2026, 3, 29, 7, 0, tzinfo=PARIS)
    assert start.utcoffset() == timedelta(hours=1)   # CET
    assert end.utcoffset() == timedelta(hours=2)     # CEST
    # длительность — по мгновениям (UTC): вычитание в одной зоне посчитало бы
    # стеночные часы (8 ч), а окно реально короче на час перевода
    assert end.astimezone(UTC) - start.astimezone(UTC) == timedelta(hours=7)


def test_window_night_of_autumn_back():
    """25.10.2026 в 03:00 CEST часы назад: окно 9 ч; границы те же по стенке."""
    start, end, key = nv.night_window(datetime(2026, 10, 25, 7, 9, tzinfo=PARIS))
    assert key == "2026-10-25"
    assert start == datetime(2026, 10, 24, 23, 0, tzinfo=PARIS)
    assert end == datetime(2026, 10, 25, 7, 0, tzinfo=PARIS)
    assert start.utcoffset() == timedelta(hours=2)   # CEST
    assert end.utcoffset() == timedelta(hours=1)     # CET
    assert end.astimezone(UTC) - start.astimezone(UTC) == timedelta(hours=9)


@pytest.mark.parametrize("day, month", [(28, 12), (28, 3), (24, 10)])
def test_window_edges_23_in_07_out(day, month):
    """Ровно 23:00 накануне входит в окно, ровно 07:00 — нет (обычная ночь и
    обе ночи перевода часов)."""
    start, end, _key = nv.night_window(datetime(2026, month, day + 1, 7, 9,
                                                tzinfo=PARIS))
    exactly_start = datetime(2026, month, day, 23, 0, tzinfo=PARIS)
    exactly_end = datetime(2026, month, day + 1, 7, 0, tzinfo=PARIS)
    assert start <= exactly_start < end
    assert not (start <= exactly_end < end)


# --- бюджет времени ----------------------------------------------------------------------------------


def test_call_timeout_formula_and_no_call_without_time(monkeypatch):
    """Правило 4 (время): одна функция call_timeout() =
    min(30, deadline - 60 - now) — таймаут КАЖДОГО вызова сбора; 60 с
    всегда резерв доставки; <= 0 — вызов не делается (rc 124, «нет
    времени»), subprocess не запускается."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(nv.time, "monotonic", lambda: clock["now"])
    made = []

    def fake_run(argv, timeout=None):
        made.append((tuple(str(a) for a in argv), timeout))
        return 0, "{}", ""

    monkeypatch.setattr(nv, "_run", fake_run)
    runner = nv.BudgetRunner(budget_s=1000.0)      # deadline = 2000
    assert runner.call_timeout() == 30.0           # min(30, 2000-60-1000)
    runner.run(["gh", "api", "x"])
    assert made[-1] == (("gh", "api", "x"), 30.0)
    clock["now"] = 1920.0
    assert runner.call_timeout() == 20.0           # меньше резерва — меньше таймаут
    clock["now"] = 1940.0
    assert runner.call_timeout() == 0.0            # ровно резерв — нет времени
    rc, _out, err = runner.run(["gh", "api", "x"])
    assert rc == 124 and err == nv.WORD_NO_TIME
    assert len(made) == 1                           # вызов не делался вовсе
    clock["now"] = 1990.0                          # срок просрочен — тоже
    rc, _out, _err = runner.run(["gh", "api", "x"])
    assert rc == 124 and len(made) == 1


# --- GitHub: запуски и задания ----------------------------------------------------------------------


def test_runs_query_filters_created_window_without_event(monkeypatch):
    """Запуски: фильтр created=<окно> ISO UTC, per_page=100, без event=
    (ночной запуск бывает и schedule)."""
    runner = make_runner(monkeypatch)
    nv.verdict(NOW)
    runs_urls = [c[2] for c in runner.calls
                 if c[:2] == ("gh", "api")
                 and "workflows/nightly.yml/runs?" in c[2]]
    assert runs_urls
    for url in runs_urls:
        assert "branch=main" in url
        assert f"created={WINDOW_ISO}" in url
        assert f"per_page={nv.GH_PER_PAGE}" in url
        assert "event=" not in url


def test_jobs_query_uses_attempt_endpoint(monkeypatch):
    runner = make_runner(monkeypatch)
    nv.verdict(NOW)
    jobs_urls = [c[2] for c in runner.calls
                 if c[:2] == ("gh", "api") and "/jobs" in c[2]]
    assert jobs_urls
    for url in jobs_urls:
        assert "/attempts/1/jobs?per_page=100" in url


def test_run_outside_window_is_not_taken(monkeypatch):
    runs = green_runs()
    runs[AGENTS] = [gh_run(AGENTS, 201, AFTER_WINDOW_AT),
                    gh_run(AGENTS, 202, BEFORE_WINDOW_AT)]
    runner = make_runner(monkeypatch, runs=runs)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-agents")
    assert comp["status"] == nv.STATUS_MISSING
    # запуска в окне нет — задания не спрашивались вовсе
    jobs_calls = [c for c in runner.calls
                  if c[:2] == ("gh", "api") and "/actions/runs/" in c[2]]
    assert not any("hollywool-agents" in c[2] for c in jobs_calls)
    assert "прогон отсутствует" in data["line"]


def test_latest_of_two_runs_in_window_is_taken(monkeypatch):
    runs = green_runs()
    runs[AGENTS] = [gh_run(AGENTS, 101, IN_WINDOW_AT),
                    gh_run(AGENTS, 301, LATER_IN_WINDOW_AT)]
    jobs = green_jobs()
    jobs[301] = [gh_job("window-check", "success"),
                 gh_job("full-suite (1/2)", "failure"),
                 gh_job("full-suite (2/2)", "success")]
    runner = make_runner(monkeypatch, runs=runs, jobs=jobs)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-agents")
    assert comp["status"] == nv.STATUS_RED
    assert comp["detail"] == "failure"
    assert comp["url"] == f"https://github.com/{AGENTS}/actions/runs/301"
    assert any("/actions/runs/301/" in c[2] for c in runner.calls)
    assert not any("/actions/runs/101/" in c[2] for c in runner.calls)
    assert "провален" in data["line"]


def test_window_check_success_full_suite_skipped_is_not_green(monkeypatch):
    """Главный ложный-зелёный случай: conclusion запуска success, окно зелёное,
    набор skipped — не зелёное, «пропущен». Негативный контроль: тест падает,
    если считать зелёным по conclusion запуска."""
    runs = green_runs()
    runs[AGENTS] = [gh_run(AGENTS, 101, IN_WINDOW_AT, conclusion="success")]
    jobs = green_jobs()
    jobs[101] = [gh_job("window-check", "success"),
                 gh_job("full-suite (1/2)", "skipped"),
                 gh_job("full-suite (2/2)", "skipped")]
    make_runner(monkeypatch, runs=runs, jobs=jobs)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-agents")
    assert comp["status"] == nv.STATUS_RED
    assert comp["detail"] == nv.WORD_SKIPPED
    assert "НЕ зелёное" in data["line"] and "пропущен" in data["line"]
    assert comp["url"] in data["line"]


def test_run_in_progress_is_running(monkeypatch):
    runs = green_runs()
    runs[AGENTS] = [gh_run(AGENTS, 101, IN_WINDOW_AT, status="in_progress",
                           conclusion=None)]
    make_runner(monkeypatch, runs=runs)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-agents")
    assert comp["status"] == nv.STATUS_RUNNING
    assert "ещё идёт" in data["line"] and comp["url"] in data["line"]


def test_gh_failure_is_unknown_not_green(monkeypatch):
    make_runner(monkeypatch, gh_rc=1)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-agents")
    assert comp["status"] == nv.STATUS_UNKNOWN
    assert "неизвестно" in data["line"] and "НЕ зелёное" in data["line"]


def test_gh_garbage_json_is_unknown(monkeypatch):
    make_runner(monkeypatch, runs_body="мусор вместо JSON")
    data = nv.verdict(NOW)
    assert component(data, "hollywool-agents")["status"] == nv.STATUS_UNKNOWN


def test_jobs_garbage_json_is_unknown(monkeypatch):
    make_runner(monkeypatch, jobs_body="{")
    data = nv.verdict(NOW)
    assert component(data, "hollywool-agents")["status"] == nv.STATUS_UNKNOWN


def test_missing_required_shard_is_red(monkeypatch):
    """Нет обязательного задания (шарда 2/2), остальные зелёные — красное:
    «нет задания <имя>», а не «заданий меньше нормы»."""
    jobs = green_jobs()
    jobs[101] = [gh_job("window-check", "success"),
                 gh_job("full-suite (1/2)", "success")]
    make_runner(monkeypatch, jobs=jobs)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-agents")
    assert comp["status"] == nv.STATUS_RED
    assert comp["detail"] == "нет задания full-suite (2/2)"
    assert "нет задания full-suite (2/2)" in data["line"]


def test_missing_nightly_full_in_ru_is_red(monkeypatch):
    jobs = green_jobs()
    jobs[103] = []
    make_runner(monkeypatch, jobs=jobs)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-ru")
    assert comp["status"] == nv.STATUS_RED
    assert comp["detail"] == "нет задания nightly-full; нет задания nightly-heavy"


def test_red_job_on_second_jobs_page_is_seen(monkeypatch):
    """Красное задание на второй странице jobs не теряется: ночь красная с
    причиной failure, а не «нет задания»."""
    jobs = green_jobs()
    page1 = [gh_job("window-check", "success"),
             gh_job("full-suite (1/2)", "success")]
    page1 += [gh_job(f"pad-{i}", "success")
              for i in range(nv.GH_PER_PAGE - len(page1))]
    jobs[101] = page1 + [gh_job("full-suite (2/2)", "failure")]
    runner = make_runner(monkeypatch, jobs=jobs)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-agents")
    assert comp["status"] == nv.STATUS_RED
    assert comp["detail"] == "failure"
    assert any("&page=2" in c[2] for c in runner.calls
               if c[:2] == ("gh", "api") and "/jobs" in c[2])


def test_run_on_second_runs_page_is_found(monkeypatch):
    """Нужный запуск на второй странице runs не теряется: не missing."""
    runs = {}
    for repo, run_id in ((AGENTS, 101), (SHOPWARE, 102), (RU, 103)):
        older = [gh_run(repo, 5000 + i, "2026-12-01T01:00:00Z")
                 for i in range(nv.GH_PER_PAGE)]
        runs[repo] = older + [gh_run(repo, run_id, IN_WINDOW_AT)]
    runner = make_runner(monkeypatch, runs=runs)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-agents")
    assert comp["status"] == nv.STATUS_OK
    assert comp["url"] == f"https://github.com/{AGENTS}/actions/runs/101"
    assert any("&page=2" in c[2] for c in runner.calls
               if c[:2] == ("gh", "api")
               and "workflows/nightly.yml/runs?" in c[2])


# --- ci-night-shift: night.json ---------------------------------------------------------------------


def test_night_json_green_full_step_is_green(monkeypatch, _tmp_home):
    make_runner(monkeypatch)
    write_night(_tmp_home, True)
    data = nv.verdict(NOW)
    assert component(data, "ci-night-shift")["status"] == nv.STATUS_OK
    assert "ci-night-shift" not in data["line"]


def test_night_json_failed_result_is_red(monkeypatch, _tmp_home):
    make_runner(monkeypatch)
    write_night(_tmp_home, "набор упал: 2 теста")
    data = nv.verdict(NOW)
    comp = component(data, "ci-night-shift")
    assert comp["status"] == nv.STATUS_RED
    assert "набор упал: 2 теста" in data["line"] and "НЕ зелёное" in data["line"]


def test_night_json_result_false_is_red(monkeypatch, _tmp_home):
    make_runner(monkeypatch)
    write_night(_tmp_home, False)
    data = nv.verdict(NOW)
    comp = component(data, "ci-night-shift")
    assert comp["status"] == nv.STATUS_RED
    assert "ci-night-shift" in data["line"]


def test_night_json_started_at_stale_is_missing(monkeypatch, _tmp_home):
    make_runner(monkeypatch)
    write_night(_tmp_home, True, started_at=STARTED_STALE)
    data = nv.verdict(NOW)
    assert component(data, "ci-night-shift")["status"] == nv.STATUS_MISSING


def test_night_json_night_is_taken_from_started_at_not_mtime(
        monkeypatch, _tmp_home):
    """Ночь файла — по started_at, mtime не участвует: просроченный по mtime
    файл со свежим started_at зелёный; свежий mtime с просроченным started_at
    не зелёный."""
    make_runner(monkeypatch)
    path = write_night(_tmp_home, True)
    stamp = MTIME_STALE.timestamp()
    os.utime(path, (stamp, stamp))
    assert component(nv.verdict(NOW),
                     "ci-night-shift")["status"] == nv.STATUS_OK
    path = write_night(_tmp_home, True, started_at=STARTED_STALE)
    stamp = MTIME_FRESH.timestamp()
    os.utime(path, (stamp, stamp))
    assert component(nv.verdict(NOW),
                     "ci-night-shift")["status"] == nv.STATUS_MISSING


def test_night_json_without_started_at_is_unknown_old_format(
        monkeypatch, _tmp_home):
    """Старый файл без started_at — честное «неизвестно: старый формат»,
    не зелёный и не missing."""
    make_runner(monkeypatch)
    path = write_night(_tmp_home, True)
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["started_at"]
    path.write_text(json.dumps(data), encoding="utf-8")
    verdict = nv.verdict(NOW)
    comp = component(verdict, "ci-night-shift")
    assert comp["status"] == nv.STATUS_UNKNOWN
    assert comp["detail"] == "старый формат"
    assert "старый формат" in verdict["line"]


def test_night_json_absent_is_unknown_no_file(monkeypatch, _tmp_home):
    """Круг 5: нет файла night.json — unknown «нет файла», а не missing
    «прогон отсутствует»: о самом прогоне сказать нечего."""
    make_runner(monkeypatch)
    data = nv.verdict(NOW)
    comp = component(data, "ci-night-shift")
    assert comp["status"] == nv.STATUS_UNKNOWN
    assert comp["detail"] == nv.WORD_NO_FILE
    assert "нет файла" in data["line"]


def test_night_json_broken_is_unknown(monkeypatch, _tmp_home):
    make_runner(monkeypatch)
    path = _tmp_home / ".local" / "state" / "hw-morning" / "night.json"
    path.parent.mkdir(parents=True)
    path.write_text("{не json", encoding="utf-8")
    data = nv.verdict(NOW)
    assert component(data, "ci-night-shift")["status"] == nv.STATUS_UNKNOWN


def test_night_json_two_full_steps_is_unknown(monkeypatch, _tmp_home):
    """Ровно один шаг full: двух шагов файл не обещает ничего честного."""
    make_runner(monkeypatch)
    write_night(_tmp_home, True,
                extra_steps=[{"step": "full", "repo": SHOPWARE, "sha": SHA,
                              "result": True}])
    data = nv.verdict(NOW)
    comp = component(data, "ci-night-shift")
    assert comp["status"] == nv.STATUS_UNKNOWN
    assert "шагов full: 2" in comp["detail"]


def test_night_json_full_step_from_other_shift_is_unknown(monkeypatch, _tmp_home):
    """Шаг full с чужими repo/sha (не равными верхним полям файла) — не зелёное."""
    make_runner(monkeypatch)
    path = write_night(_tmp_home, True)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["steps"][1]["repo"] = "other-repo"
    path.write_text(json.dumps(data), encoding="utf-8")
    verdict = nv.verdict(NOW)
    comp = component(verdict, "ci-night-shift")
    assert comp["status"] == nv.STATUS_UNKNOWN
    assert "не из этой смены" in comp["detail"]


# --- hw-run-night.service ---------------------------------------------------------------------------


def test_hw_run_night_green_is_ok(monkeypatch, _tmp_home):
    make_runner(monkeypatch)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    assert component(data, "hw-run-night")["status"] == nv.STATUS_OK


def test_hw_run_night_running_is_running(monkeypatch, _tmp_home):
    """Юнит идёт (active) — running, второй такт таймера отчитает итог."""
    make_runner(monkeypatch, systemctl=SYSTEMCTL_RUNNING)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    comp = component(data, "hw-run-night")
    assert comp["status"] == nv.STATUS_RUNNING
    assert "ещё идёт" in data["line"]


def test_hw_run_night_exit_code_is_red(monkeypatch, _tmp_home):
    make_runner(monkeypatch, systemctl=SYSTEMCTL_EXIT_CODE)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    comp = component(data, "hw-run-night")
    assert comp["status"] == nv.STATUS_RED
    assert "Result=exit-code" in data["line"]


def test_hw_run_night_failed_result_is_red(monkeypatch, _tmp_home):
    make_runner(monkeypatch, systemctl=SYSTEMCTL_FAILED)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    comp = component(data, "hw-run-night")
    assert comp["status"] == nv.STATUS_RED
    assert "Result=failed" in data["line"]


def test_hw_run_night_daytime_restart_is_missing(monkeypatch, _tmp_home):
    """Дневной перезапуск (старт вне окна) — «нет данных о ночном запуске»:
    честное не-зелёное без выдумки журнала."""
    make_runner(monkeypatch, systemctl=SYSTEMCTL_DAYTIME)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    comp = component(data, "hw-run-night")
    assert comp["status"] == nv.STATUS_MISSING
    assert comp["detail"] == nv.WORD_NO_NIGHT_DATA
    assert "нет данных о ночном запуске" in data["line"]


def test_hw_run_night_never_started_is_missing(monkeypatch, _tmp_home):
    make_runner(monkeypatch, systemctl=SYSTEMCTL_NO_START)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    comp = component(data, "hw-run-night")
    assert comp["status"] == nv.STATUS_MISSING
    assert "нет данных о ночном запуске" in data["line"]


def test_hw_run_night_exit_before_start_is_unknown(monkeypatch, _tmp_home):
    """Выход раньше старта — показания юнита противоречивы, не зелёное и не
    красное: неизвестно."""
    weird = systemctl_show(started="Fri 2026-12-11 06:12:00 CET",
                           exited="Fri 2026-12-11 00:30:00 CET")
    make_runner(monkeypatch, systemctl=weird)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    comp = component(data, "hw-run-night")
    assert comp["status"] == nv.STATUS_UNKNOWN
    assert "неизвестно" in data["line"]


def test_hw_run_night_systemctl_error_is_unknown(monkeypatch, _tmp_home):
    make_runner(monkeypatch, systemctl_rc=1)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    assert component(data, "hw-run-night")["status"] == nv.STATUS_UNKNOWN


# --- строка, доставка и коды выхода -----------------------------------------------------------------


def test_all_green_line_is_delivered_rc0(monkeypatch, _tmp_home, capsys):
    make_runner(monkeypatch)
    write_night(_tmp_home)
    monkeypatch.setattr(nv, "_now", lambda: NOW)
    sent = []
    monkeypatch.setattr(nv.hw_duties, "load_registry",
                        lambda path=None: {"sink": {"cmd": ["orca-sink"]}})
    monkeypatch.setattr(nv.hw_duties, "_send",
                        lambda argv, timeout_s=None: sent.append(argv) or True)
    assert nv.main([]) == 0
    line = capsys.readouterr().out.strip()
    assert line == f"Ночь {KEY}: всё зелёное"
    assert sent and sent[0] == ["orca-sink", line]


def test_not_green_line_is_still_delivered_rc0(monkeypatch, _tmp_home, capsys):
    """Тревога — сама строка: не зелёная ночь не делает код ненулевым."""
    runs = green_runs()
    jobs = green_jobs()
    jobs[101] = [gh_job("window-check", "success"),
                 gh_job("full-suite (1/2)", "skipped"),
                 gh_job("full-suite (2/2)", "skipped")]
    make_runner(monkeypatch, runs=runs, jobs=jobs)
    write_night(_tmp_home)
    monkeypatch.setattr(nv, "_now", lambda: NOW)
    monkeypatch.setattr(nv.hw_duties, "load_registry",
                        lambda path=None: {"sink": {"cmd": ["orca-sink"]}})
    monkeypatch.setattr(nv.hw_duties, "_send",
                        lambda argv, timeout_s=None: True)
    assert nv.main([]) == 0
    assert "пропущен" in capsys.readouterr().out


def test_sink_refusal_gives_rc1(monkeypatch, _tmp_home):
    make_runner(monkeypatch)
    write_night(_tmp_home)
    monkeypatch.setattr(nv, "_now", lambda: NOW)
    monkeypatch.setattr(nv.hw_duties, "load_registry",
                        lambda path=None: {"sink": {"cmd": ["orca-sink"]}})
    monkeypatch.setattr(nv.hw_duties, "_send",
                        lambda argv, timeout_s=None: False)
    assert nv.main([]) == 1


def test_print_flag_skips_delivery(monkeypatch, _tmp_home, capsys):
    make_runner(monkeypatch)
    write_night(_tmp_home)
    monkeypatch.setattr(nv, "_now", lambda: NOW)

    def _boom(path=None):
        raise AssertionError("доставка не должна зваться при --print")

    monkeypatch.setattr(nv.hw_duties, "load_registry", _boom)
    sent = []
    monkeypatch.setattr(nv.hw_duties, "_send",
                        lambda argv, timeout_s=None: sent.append(argv) or False)
    assert nv.main(["--print"]) == 0
    assert capsys.readouterr().out.strip() == f"Ночь {KEY}: всё зелёное"
    assert sent == []


def test_print_makes_no_orca_calls(monkeypatch, _tmp_home, tmp_path, capsys):
    """--print — ноль вызовов orca: печать строки без доставки."""
    make_runner(monkeypatch)
    write_night(_tmp_home)
    monkeypatch.setattr(nv, "_now", lambda: NOW)
    orca_sink(monkeypatch, tmp_path)
    assert nv.main(["--print"]) == 0
    assert capsys.readouterr().out.strip() == f"Ночь {KEY}: всё зелёное"
    assert orca_calls(tmp_path) == []


def test_main_sink_show_refused_rc1_and_no_set(monkeypatch, _tmp_home, tmp_path):
    """show отказал — код 1, set не вызывался вовсе: чужой текст не затирается."""
    make_runner(monkeypatch)
    write_night(_tmp_home)
    monkeypatch.setattr(nv, "_now", lambda: NOW)
    orca_sink(monkeypatch, tmp_path, show_rc=1)
    assert nv.main([]) == 1
    calls = orca_calls(tmp_path)
    assert calls and calls[0][:2] == ["worktree", "show"]
    assert not any(c[:2] == ["worktree", "set"] for c in calls)


def test_main_sink_set_refused_rc1(monkeypatch, _tmp_home, tmp_path):
    make_runner(monkeypatch)
    write_night(_tmp_home)
    monkeypatch.setattr(nv, "_now", lambda: NOW)
    orca_sink(monkeypatch, tmp_path, set_rc=1)
    assert nv.main([]) == 1
    assert any(c[:2] == ["worktree", "set"] for c in orca_calls(tmp_path))


def test_main_one_failed_source_line_delivered_rc0(
        monkeypatch, _tmp_home, tmp_path, capsys):
    """Один источник упал (gh) — остальные прочитаны, строка с «неизвестно»
    доставлена, код 0: тревога — сама строка."""
    make_runner(monkeypatch, gh_rc=1)
    write_night(_tmp_home)
    monkeypatch.setattr(nv, "_now", lambda: NOW)
    orca_sink(monkeypatch, tmp_path)
    assert nv.main([]) == 0
    sets = [c for c in orca_calls(tmp_path) if c[:2] == ["worktree", "set"]]
    assert sets
    comment = sets[0][sets[0].index("--comment") + 1]
    assert "неизвестно" in comment and "НЕ зелёное" in comment
    assert "НЕ зелёное" in capsys.readouterr().out


def test_main_delivers_under_sink_lock_in_tmp(monkeypatch, _tmp_home, tmp_path):
    """Доставка идёт через замок sink.lock (orca-путь hw_duties): файл замка
    появляется в tmp, не в домашнем каталоге."""
    make_runner(monkeypatch)
    write_night(_tmp_home)
    monkeypatch.setattr(nv, "_now", lambda: NOW)
    orca_sink(monkeypatch, tmp_path)
    assert nv.main([]) == 0
    assert (tmp_path / "sink.lock").exists()


# --- юнит и таймер ------------------------------------------------------------------------------------


def unit_argv(home) -> list[str]:
    """argv строки ExecStart юнита, как её соберёт systemd (%h — аргумент)."""
    text = (REPO / "orchestration" / "systemd-user" /
            "hw-night-verdict.service").read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if ln.startswith("ExecStart="))
    match = re.fullmatch(r"ExecStart=/bin/sh -c '(.*)' (\S+) %h", line)
    assert match, line
    return ["/bin/sh", "-c", match.group(1).replace("$$", "$"), match.group(2),
            str(home)]


def test_unit_execstart_resolves_night_verdict_from_release(tmp_path):
    """Не разрешился симлинк hw-run — отказ, а не запуск относительно cwd;
    симлинк ведёт в релиз — запускается night_verdict.py релиза."""
    argv = unit_argv(tmp_path / "home")
    cwd = tmp_path / "cwd"
    (cwd / "orchestration").mkdir(parents=True)
    trap = cwd / "orchestration" / "night_verdict.py"
    trap.write_text("open('ran', 'w').write('x')\n", encoding="utf-8")
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=30)
    assert proc.returncode != 0
    assert not (cwd / "ran").exists()
    release = tmp_path / "release"
    (release / "bin").mkdir(parents=True)
    (release / "orchestration").mkdir()
    (release / "bin" / "hw-run").write_text("", encoding="utf-8")
    marker = tmp_path / "release-ran"
    (release / "orchestration" / "night_verdict.py").write_text(
        f"open({str(marker)!r}, 'w').write('x')\n", encoding="utf-8")
    (tmp_path / "home" / ".local" / "bin").mkdir(parents=True)
    (tmp_path / "home" / ".local" / "bin" / "hw-run").symlink_to(
        release / "bin" / "hw-run")
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert marker.exists() and not (cwd / "ran").exists()


def test_service_contract():
    text = (REPO / "orchestration" / "systemd-user" /
            "hw-night-verdict.service").read_text(encoding="utf-8")
    assert "Type=oneshot" in text
    assert "OnFailure=hollywool-hw-work-failure@%N.service" in text
    # бюджет программы 240 с оставляет запас до потолка юнита
    assert "TimeoutStartSec=5min" in text
    assert nv.TOTAL_BUDGET_S < 300


def test_timer_fires_twice_in_the_morning_and_persists():
    text = (REPO / "orchestration" / "systemd-user" /
            "hw-night-verdict.timer").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 07:10:00 Europe/Paris" in text
    assert "OnCalendar=*-*-* 10:00:00 Europe/Paris" in text
    assert "Persistent=true" in text
    assert "Unit=hw-night-verdict.service" in text


# --- круг 3 (ревью #809): пути ложного зелёного ------------------------------------------------------


@pytest.mark.parametrize("attempt", [None, 0, "1"])
def test_run_attempt_not_positive_int_is_unknown(monkeypatch, attempt):
    """Пункт 2: run_attempt обязателен и целый положительный у выбранного
    запуска: мусор — unknown, молчаливая подстановка 1 не допускается."""
    runs = green_runs()
    runs[AGENTS] = [gh_run(AGENTS, 101, IN_WINDOW_AT, attempt=attempt)]
    runner = make_runner(monkeypatch, runs=runs)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-agents")
    assert comp["status"] == nv.STATUS_UNKNOWN
    assert not any("/actions/runs/101/" in c[2] for c in runner.calls
                   if c[:2] == ("gh", "api") and "/jobs" in c[2])


def test_run_created_at_without_zone_is_unknown(monkeypatch):
    """Пункт 3: created_at без явного пояса — unknown для репо: время
    запуска неопределимо, UTC не подставляется молча."""
    runs = green_runs()
    runs[AGENTS] = [gh_run(AGENTS, 101, "2026-12-11T00:01:30")]
    make_runner(monkeypatch, runs=runs)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-agents")
    assert comp["status"] == nv.STATUS_UNKNOWN


@pytest.mark.parametrize("run_id", [None, "101", 101.0, 0, -5])
def test_run_record_without_valid_int_id_is_unknown(monkeypatch, run_id):
    """Правило 1 (выбор запуска): валидный ПОЛОЖИТЕЛЬНЫЙ int id у каждого
    запуска в окне: мусор, включая 0 и отрицательный, — unknown для репо
    (не missing и не пропуск): такая запись могла быть ночным запуском."""
    runs = green_runs()
    runs[AGENTS] = [{"id": run_id, "created_at": IN_WINDOW_AT,
                     "status": "completed", "conclusion": "success",
                     "run_attempt": 1,
                     "html_url": f"https://github.com/{AGENTS}/actions/runs/101"}]
    runner = make_runner(monkeypatch, runs=runs)
    data = nv.verdict(NOW)
    assert component(data, "hollywool-agents")["status"] == nv.STATUS_UNKNOWN
    # запуск не выбран — задания этого репо не спрашивались вовсе
    assert not any("/actions/runs/" in c[2] and "/jobs" in c[2]
                   and AGENTS in c[2] for c in runner.calls
                   if c[:2] == ("gh", "api"))


def test_two_runs_with_same_max_created_at_is_unknown(monkeypatch):
    """Пункт 3: два запуска с одинаковым максимальным created_at — unknown:
    «первый попавшийся» выбирал бы произвольный запуск."""
    runs = green_runs()
    runs[AGENTS] = [gh_run(AGENTS, 101, IN_WINDOW_AT),
                    gh_run(AGENTS, 301, IN_WINDOW_AT)]
    make_runner(monkeypatch, runs=runs)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-agents")
    assert comp["status"] == nv.STATUS_UNKNOWN


@pytest.mark.parametrize("repo, sha", [
    ("", SHA), (None, SHA), (123, SHA),
    (SHOPWARE, "abc"), (SHOPWARE, None), (SHOPWARE, "a" * 41),
    (SHOPWARE, "Z" * 40),
])
def test_night_json_bad_top_repo_or_sha_is_unknown(
        monkeypatch, _tmp_home, repo, sha):
    """Пункт 4: верхние repo (непустая строка) и sha (40 hex) обязательны:
    пустой repo или не-hex sha — unknown, равенство полей шага их не спасает."""
    make_runner(monkeypatch)
    write_night(_tmp_home, True, repo=repo, sha=sha)
    data = nv.verdict(NOW)
    comp = component(data, "ci-night-shift")
    assert comp["status"] == nv.STATUS_UNKNOWN
    assert "НЕ зелёное" in data["line"]


@pytest.mark.parametrize("started", ["2026-12-11", "2026-12-11T03:30:00"])
def test_night_json_started_at_without_time_or_offset_is_unknown(
        monkeypatch, _tmp_home, started):
    """Пункт 5: started_at принимается только датой-временем со временем и
    явным смещением: дата без времени или время без пояса — unknown, UTC не
    подставляется молча."""
    make_runner(monkeypatch)
    write_night(_tmp_home, True, started_at=started)
    data = nv.verdict(NOW)
    comp = component(data, "ci-night-shift")
    assert comp["status"] == nv.STATUS_UNKNOWN


def test_night_json_invalid_utf8_is_unknown_line_still_delivered(
        monkeypatch, _tmp_home, tmp_path, capsys):
    """Пункт 6: файл ночи не в UTF-8 (UnicodeDecodeError чтения) — unknown
    источника, а не отказ программы: строка собирается и доставляется, код 0."""
    make_runner(monkeypatch)
    path = _tmp_home / ".local" / "state" / "hw-morning" / "night.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe{bad")
    monkeypatch.setattr(nv, "_now", lambda: NOW)
    orca_sink(monkeypatch, tmp_path)
    assert nv.main([]) == 0
    out = capsys.readouterr().out
    assert "НЕ зелёное" in out and "ci-night-shift" in out and "неизвестно" in out
    sets = [c for c in orca_calls(tmp_path) if c[:2] == ["worktree", "set"]]
    assert sets and "ci-night-shift" in sets[0][sets[0].index("--comment") + 1]


def test_night_json_unreadable_file_is_unknown_line_still_delivered(
        monkeypatch, _tmp_home, tmp_path, capsys):
    """Пункт 6 (подтверждение): OSError чтения (каталог вместо файла) —
    unknown источника, строка доставляется, код 0."""
    make_runner(monkeypatch)
    path = _tmp_home / ".local" / "state" / "hw-morning" / "night.json"
    path.parent.mkdir(parents=True)
    path.mkdir()
    monkeypatch.setattr(nv, "_now", lambda: NOW)
    orca_sink(monkeypatch, tmp_path)
    assert nv.main([]) == 0
    out = capsys.readouterr().out
    assert "ci-night-shift" in out and "неизвестно" in out
    assert any(c[:2] == ["worktree", "set"] for c in orca_calls(tmp_path))


def test_hw_run_night_queries_exec_code_and_status(monkeypatch, _tmp_home):
    """Пункт 7: systemctl show спрашивает ещё ExecMainCode и ExecMainStatus —
    без них снимок после reset-failed выглядел бы зелёным."""
    runner = make_runner(monkeypatch)
    write_night(_tmp_home)
    nv.verdict(NOW)
    systemctl_calls = [c for c in runner.calls if c[:2] == ("systemctl", "--user")]
    assert systemctl_calls
    assert "ExecMainCode" in systemctl_calls[0]
    assert "ExecMainStatus" in systemctl_calls[0]


def test_hw_run_night_reset_failed_snapshot_is_red(monkeypatch, _tmp_home):
    """Пункт 7: снимок после reset-failed — Result=success, но
    ExecMainStatus=1: красное, не зелёное (главный ложный-зелёный юнита)."""
    make_runner(monkeypatch,
                systemctl=systemctl_show(result="success", main_status="1"))
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    comp = component(data, "hw-run-night")
    assert comp["status"] == nv.STATUS_RED
    assert comp["detail"] == "ExecMainStatus=1"
    assert "ExecMainStatus=1" in data["line"]


def test_hw_run_night_killed_by_signal_is_red(monkeypatch, _tmp_home):
    """Пункт 7: процесс убит сигналом — ExecMainCode=2 (CLD_KILLED) и код
    сигнала: красное даже при Result=success."""
    make_runner(monkeypatch,
                systemctl=systemctl_show(main_code="2", main_status="15"))
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    comp = component(data, "hw-run-night")
    assert comp["status"] == nv.STATUS_RED
    assert comp["detail"] == "ExecMainCode=2"


def test_hw_run_night_exec_main_code_word_form_is_green(monkeypatch, _tmp_home):
    """Пункт 7: systemctl show печатает ExecMainCode числом (живой вывод
    хоста: ExecMainCode=1); слово CLD_EXITED тоже принимается."""
    make_runner(monkeypatch, systemctl=systemctl_show(main_code="CLD_EXITED"))
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    assert component(data, "hw-run-night")["status"] == nv.STATUS_OK


def test_hw_run_night_no_exec_props_is_unknown(monkeypatch, _tmp_home):
    """Пункт 7: нет свойств ExecMainCode/ExecMainStatus — unknown, не зелёное."""
    make_runner(monkeypatch, systemctl=SYSTEMCTL_NO_EXEC_PROPS)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    comp = component(data, "hw-run-night")
    assert comp["status"] == nv.STATUS_UNKNOWN


def test_hw_run_night_active_with_daytime_start_is_missing(
        monkeypatch, _tmp_home):
    """Пункт 8: порядок — сначала время старта и окно. Юнит активен, но
    стартовал днём — missing «нет данных», а не «ещё идёт»."""
    make_runner(monkeypatch,
                systemctl=systemctl_show(active="active",
                                         started="Thu 2026-12-10 09:00:00 CET",
                                         exited=""))
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    comp = component(data, "hw-run-night")
    assert comp["status"] == nv.STATUS_MISSING
    assert comp["detail"] == nv.WORD_NO_NIGHT_DATA


def test_deliver_passes_program_deadline_to_sink(monkeypatch):
    """Пункт 9: срок программы уходит в доставку — hw_duties пересчитывает
    остаток до этого абсолютного срока перед замком, show и set; без runner —
    прежний режим сторожа (срока нет)."""
    captured = {}
    monkeypatch.setattr(nv.hw_duties, "load_registry",
                        lambda path=None: {"sink": {"cmd": ["orca-sink"]}})

    def fake_deliver(registry, sink_cmd, message, timeout_s=None, deadline=None):
        captured["deadline"] = deadline
        return True

    monkeypatch.setattr(nv.hw_duties, "deliver_sink", fake_deliver)
    runner = nv.BudgetRunner(budget_s=100)
    assert nv._deliver("строка", runner=runner) is True
    assert captured["deadline"] == runner.deadline
    assert nv._deliver("строка") is True
    assert captured["deadline"] is None


def test_slow_pages_leave_60s_before_delivery_and_deliver(
        monkeypatch, _tmp_home, tmp_path):
    """Правило 4: медленные страницы (монотонное время течёт только внутри
    подменного gh, каждый вызов съедает весь выданный таймаут) — перед
    доставкой остаётся не меньше 60 с минус погрешность, оставшиеся
    источники unknown «нет времени», строка всё равно доставлена."""
    write_night(_tmp_home)
    clock = {"now": 1000.0}
    monkeypatch.setattr(nv.time, "monotonic", lambda: clock["now"])
    runs, jobs = green_runs(), green_jobs()

    def slow_run(argv, timeout=None):
        argv = tuple(str(a) for a in argv)
        if timeout:
            clock["now"] += timeout   # каждый вызов тратит весь свой таймаут
        if argv[:2] == ("systemctl", "--user"):
            return 0, SYSTEMCTL_GREEN, ""
        if argv[:2] == ("gh", "api"):
            url = argv[2]
            if url.endswith("/git/ref/heads/main"):
                return 0, json.dumps({"object": {"type": "commit", "sha": SHA}}), ""
            page = int(url.split("&page=")[1]) if "&page=" in url else 1
            if "workflows/nightly.yml/runs?" in url:
                repo = url.removeprefix("repos/").split("/actions/")[0]
                page_runs = runs.get(repo, [])[
                    (page - 1) * nv.GH_PER_PAGE:page * nv.GH_PER_PAGE]
                return 0, json.dumps({"total_count": len(page_runs),
                                      "workflow_runs": page_runs}), ""
            run_id = int(url.split("/actions/runs/")[1].split("/attempts/")[0])
            page_jobs = jobs.get(run_id, [])[
                (page - 1) * nv.GH_PER_PAGE:page * nv.GH_PER_PAGE]
            return 0, json.dumps({"total_count": len(page_jobs),
                                  "jobs": page_jobs}), ""
        return 99, "", f"неожиданная команда: {argv}"

    monkeypatch.setattr(nv, "_run", slow_run)
    runner = nv.BudgetRunner(budget_s=240.0)
    data = nv.verdict(NOW, runner=runner)
    statuses = {c["name"]: c["status"] for c in data["components"]}
    assert statuses["hollywool-agents"] == nv.STATUS_OK      # успели собраться
    assert statuses["shopware"] == nv.STATUS_OK
    assert statuses["hollywool-ru"] == nv.STATUS_OK
    assert statuses["ci-night-shift"] == nv.STATUS_UNKNOWN   # нет времени
    assert statuses["hw-run-night"] == nv.STATUS_UNKNOWN
    assert component(data, "ci-night-shift")["detail"] == nv.WORD_NO_TIME
    assert component(data, "hw-run-night")["detail"] == nv.WORD_NO_TIME
    # перед доставкой остаётся не меньше 60 с минус погрешность: каждый
    # вызов получил не больше deadline - 60 - now
    assert runner.deadline - nv.time.monotonic() >= 60.0 - 0.5
    # доставка из исходного срока: строка доставлена, несмотря на unknown
    orca_sink(monkeypatch, tmp_path)
    assert nv._deliver(data["line"], runner=runner) is True
    sets = [c for c in orca_calls(tmp_path) if c[:2] == ["worktree", "set"]]
    assert sets
    comment = sets[0][sets[0].index("--comment") + 1]
    assert "НЕ зелёное" in comment and "нет времени" in comment


def test_delivery_promise_is_exact_without_watchdog_claim():
    """Пункт 10: обещание доставки точное — две попытки по расписанию плюс
    OnFailure при отказе стока; если обе попытки пропущены и к включению
    хоста закрылась следующая ночь — строки нет и сигнала нет. Обещания
    «пропуск заметит сторож дел» больше нет."""
    texts = [nv.__doc__,
             (REPO / "tools" / "README.md").read_text(encoding="utf-8")]
    for text in texts:
        assert "их видит сторож" not in text
        assert "две попытки по расписанию" in text
        assert "не придёт и сигнала об этом нет" in text


# --- круг 4 (ревью #809): правила по классам --------------------------------------------------------


def test_run_conclusion_failure_is_red_even_with_green_jobs(monkeypatch):
    """Правило 1: зелёный итог GitHub — conclusion запуска success плюс
    обязательные задания: запуск failure (задания зелёные) — красное с
    итогом запуска, задания не спрашивались."""
    runs = green_runs()
    runs[AGENTS] = [gh_run(AGENTS, 101, IN_WINDOW_AT, conclusion="failure")]
    runner = make_runner(monkeypatch, runs=runs)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-agents")
    assert comp["status"] == nv.STATUS_RED
    assert comp["detail"] == "failure"
    assert comp["url"] in data["line"]
    assert not any("/actions/runs/" in c[2] and "/jobs" in c[2]
                   and AGENTS in c[2] for c in runner.calls
                   if c[:2] == ("gh", "api"))
    assert "провален" in data["line"]


def test_out_of_window_run_without_valid_id_does_not_block(monkeypatch):
    """Правило 1: положительный int id требуется запускам В ОКНЕ: запуск
    вне окна с мусорным id не делает репо неизвестным — он не выбирается."""
    runs = green_runs()
    runs[AGENTS] = [{"id": None, "created_at": AFTER_WINDOW_AT,
                     "status": "completed", "conclusion": "success",
                     "run_attempt": 1},
                    gh_run(AGENTS, 101, IN_WINDOW_AT)]
    make_runner(monkeypatch, runs=runs)
    data = nv.verdict(NOW)
    assert component(data, "hollywool-agents")["status"] == nv.STATUS_OK


def test_job_record_without_name_does_not_block_green(monkeypatch):
    """Правило 1: проверки пустых имён заданий нет (итог запуска их
    покрывает, ответы GitHub внутренне согласованы): запись без имени не
    делает репо неизвестным."""
    jobs = green_jobs()
    jobs[101].append({"conclusion": "success"})
    make_runner(monkeypatch, jobs=jobs)
    data = nv.verdict(NOW)
    assert component(data, "hollywool-agents")["status"] == nv.STATUS_OK


def test_recursion_error_in_source_is_unknown_line_delivered(
        monkeypatch, _tmp_home, tmp_path, capsys):
    """Правило 2: одна обёртка сбора источника — любое исключение (здесь
    RecursionError разбора глубоко вложенного night.json) — unknown
    источника с коротким типом ошибки; остальные источники собираются,
    строка доставляется, код 0."""
    make_runner(monkeypatch)
    path = _tmp_home / ".local" / "state" / "hw-morning" / "night.json"
    path.parent.mkdir(parents=True)
    path.write_text("[" * 200000 + "]" * 200000, encoding="utf-8")
    monkeypatch.setattr(nv, "_now", lambda: NOW)
    orca_sink(monkeypatch, tmp_path)
    assert nv.main([]) == 0
    out = capsys.readouterr().out
    assert "НЕ зелёное" in out and "ci-night-shift" in out
    assert "неизвестно: RecursionError" in out
    assert "hollywool-agents" not in out      # остальные источники зелёные
    sets = [c for c in orca_calls(tmp_path) if c[:2] == ["worktree", "set"]]
    assert sets and "RecursionError" in sets[0][sets[0].index("--comment") + 1]


def test_clean_line_replaces_control_chars_and_caps_length():
    """Правило 3: одна функция очистки итоговой строки — управляющие
    символы (перевод строки, нулевой байт) пробелом, длина — 1500."""
    assert nv._clean_line("b\nc\u0000d\ttab") == "b c d tab"
    assert nv._clean_line("x" * 2000) == "x" * (nv.LINE_MAX_CHARS - len(nv.CLIP_MARK)) + nv.CLIP_MARK


def test_line_with_control_chars_in_result_is_one_line_and_delivered(
        monkeypatch, _tmp_home, tmp_path, capsys):
    """Правило 3: result с переводом строки и \u0000 — одна строка
    (управляющие символы пробелом), доставка состоялась."""
    make_runner(monkeypatch)
    write_night(_tmp_home, "упал\nна\u0000шаге")
    monkeypatch.setattr(nv, "_now", lambda: NOW)
    orca_sink(monkeypatch, tmp_path)
    assert nv.main([]) == 0
    out = capsys.readouterr().out
    assert "\u0000" not in out
    assert out.count("\n") == 1               # одна строка
    assert "упал на шаге" in out
    sets = [c for c in orca_calls(tmp_path) if c[:2] == ["worktree", "set"]]
    assert sets
    comment = sets[0][sets[0].index("--comment") + 1]
    assert "\n" not in comment and "\u0000" not in comment
    assert "упал на шаге" in comment


def test_trust_boundary_is_stated_in_doc_and_readme():
    """Правило 5: граница доверия заявлена — night.json пишет только наш
    night_shift_run через json.dump, ответы GitHub считаются внутренне
    согласованными; повтор ключей в JSON и подобная порча — вне цели."""
    texts = [nv.__doc__,
             (REPO / "tools" / "README.md").read_text(encoding="utf-8")]
    for text in texts:
        flat = " ".join(text.split())   # переносы строк не должны ломать фразы
        assert "night.json пишет только наш night_shift_run через json.dump" \
            in flat
        assert "внутренне согласованными" in flat
        assert "вне цели" in flat


def test_watchdog_pending_has_no_delete_only_after_delivery_promise():
    """Правило 6: обещания «тревога удаляется только после доставки» нет в
    README сторожа (поведение hw_duties pending — как у origin/main);
    обещание доставки строки — две попытки по расписанию плюс OnFailure."""
    readme = (REPO / "tools" / "hw-run" / "README.md").read_text(
        encoding="utf-8")
    assert "только успешной записью" not in readme


def test_ru_without_run_is_not_connected_and_not_green(
        monkeypatch, _tmp_home):
    """У hollywool-ru нет запуска в окне — «не подключён ночной запуск»
    вместо «прогон отсутствует», и это НЕ зелёное: его тесты ночью не
    проверены (решение 11.12)."""
    runs = green_runs()
    del runs[RU]
    make_runner(monkeypatch, runs=runs)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    comp = component(data, "hollywool-ru")
    assert comp["status"] == nv.STATUS_MISSING
    assert comp["detail"] == nv.WORD_NOT_CONNECTED
    assert data["line"] == (
        f"Ночь {KEY}: НЕ зелёное — hollywool-ru: {nv.WORD_NOT_CONNECTED}")


def test_ru_not_connected_listed_with_other_red(
        monkeypatch, _tmp_home):
    """«Не подключён» — такая же причина НЕ зелёного, как чужое красное:
    строка перечисляет обе."""
    runs = green_runs()
    del runs[RU]
    jobs = green_jobs()
    jobs[102] = [gh_job("route / route", "failure"),
                 gh_job("nightly-full", "success")]
    make_runner(monkeypatch, runs=runs, jobs=jobs)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    assert data["line"] == (
        f"Ночь {KEY}: НЕ зелёное — shopware: провален: failure "
        f"(https://github.com/{SHOPWARE}/actions/runs/102); "
        f"hollywool-ru: {nv.WORD_NOT_CONNECTED}")


def test_ru_green_run_is_plain_green_without_suffix(monkeypatch, _tmp_home):
    """Подключённый прогон hollywool-ru читается как обычно — зелёный."""
    make_runner(monkeypatch)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    assert component(data, "hollywool-ru")["status"] == nv.STATUS_OK
    assert data["line"] == f"Ночь {KEY}: всё зелёное"


# --- круг 5 (ревью #809): точечные правки -------------------------------------------------------------


def test_night_json_slow_read_times_out_in_thread(monkeypatch, _tmp_home):
    """Круг 5: весь сбор ci-night-shift под call_timeout() — чтение night.json
    в отдельном потоке с join(timeout); не дождались — unknown «нет времени»,
    зависшее чтение не съедает бюджет программы навсегда."""
    class SlowCard:
        def __truediv__(self, part):
            return self

        def read_text(self, encoding=None):
            time.sleep(3.0)   # зависший/медленный диск
            return "{}"

    make_runner(monkeypatch)               # gh и systemctl мгновенны: бюджет не тратится
    monkeypatch.setattr(nv, "_home", lambda: SlowCard())
    runner = nv.BudgetRunner(budget_s=61.0)    # call_timeout() ≈ 1 с
    data = nv.verdict(NOW, runner=runner)
    comp = component(data, "ci-night-shift")
    assert comp["status"] == nv.STATUS_UNKNOWN
    assert comp["detail"] == nv.WORD_NO_TIME


def test_line_long_gh_detail_does_not_eat_next_sources(monkeypatch, _tmp_home):
    """Круг 5: каждый компонент в строке ограничен (detail — через _clip до
    200, ссылка — до 200) — общая обрезка 1500 больше не съедает следующие
    источники: длинная диагностика gh + красный hw-run-night — в строке оба
    имени и статусы."""
    long_err = "gh: длинная диагностика: " + "отказ звена " * 200

    def fake_run(argv, timeout=None):
        argv = tuple(str(a) for a in argv)
        if argv[:2] == ("systemctl", "--user"):
            return 0, SYSTEMCTL_EXIT_CODE, ""
        if argv[:2] == ("gh", "api"):
            return 1, "", long_err
        return 99, "", f"неожиданная команда: {argv}"

    monkeypatch.setattr(nv, "_run", fake_run)
    data = nv.verdict(NOW)
    line = data["line"]
    assert "hollywool-agents: неизвестно" in line
    assert "hw-run-night: провален: Result=exit-code" in line
    assert len(line) <= nv.LINE_MAX_CHARS
    # detail каждого компонента обрезан до 200: связной полосы длиннее нет
    assert "отказ звена " * 16 not in line


def test_line_clips_long_url(monkeypatch, _tmp_home):
    """Круг 5: ссылка компонента в строке обрезается до 200 знаков."""
    runs = green_runs()
    runs[AGENTS] = [gh_run(AGENTS, 101, IN_WINDOW_AT, conclusion="failure")]
    runs[AGENTS][0]["html_url"] = "https://github.com/x/actions/runs/1?" + "u" * 900
    make_runner(monkeypatch, runs=runs)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    line = data["line"]
    assert "https://github.com/x/actions/runs/1?" in line
    assert "u" * 201 not in line
    assert len(line) <= nv.LINE_MAX_CHARS


def test_hw_run_night_reset_failed_same_second_is_red(monkeypatch, _tmp_home):
    """Круг 5: после проверки ночного старта и ветки running — сначала явные
    признаки отказа (ExecMainStatus != 0 или ExecMainCode не exited), только
    потом сравнение меток выхода как условие зелёного: reset-failed, старт и
    выход в одну секунду, ExecMainStatus=1 — красное, не «неизвестно»."""
    same_second = systemctl_show(started="Fri 2026-12-11 00:30:00 CET",
                                 exited="Fri 2026-12-11 00:30:00 CET",
                                 result="success", main_status="1")
    make_runner(monkeypatch, systemctl=same_second)
    write_night(_tmp_home)
    data = nv.verdict(NOW)
    comp = component(data, "hw-run-night")
    assert comp["status"] == nv.STATUS_RED
    assert comp["detail"] == "ExecMainStatus=1"
    assert "ExecMainStatus=1" in data["line"]


def test_doc_has_no_obsolete_ru_green_phrase():
    """Круг 5: устаревшая фраза «зелёному итогу не мешает» (с 11.12 запуск
    hollywool-ru без ночного прогона — НЕ зелёное) убрана из docstring и
    README."""
    texts = [nv.__doc__,
             (REPO / "tools" / "README.md").read_text(encoding="utf-8")]
    for text in texts:
        assert "итогу не мешает" not in text


# --- круг 6: обрезка всегда видна, поиск дома под сроком ----------------------------------------------


def test_home_lookup_hang_is_no_time_not_unit_timeout(monkeypatch):
    """Круг 6: зависший поиск дома (getpwuid на NSS) идёт в потоке под
    call_timeout: источник — unknown «нет времени», сбор не висит."""
    import threading
    gate = threading.Event()
    monkeypatch.setattr(nv, "_home", lambda: gate.wait(5) and Path("/nonexistent"))
    runner = SimpleNamespace(call_timeout=lambda: 0.2)
    started = time.monotonic()
    comp = nv._ci_night_shift_component(None, None, runner)
    gate.set()
    assert time.monotonic() - started < 2
    assert comp["status"] == nv.STATUS_UNKNOWN and comp["detail"] == nv.WORD_NO_TIME


@pytest.mark.parametrize("extra", [-1, 0, 1, 2, 50])
def test_clean_line_clip_is_always_marked(extra):
    """Круг 6: строка длиннее LINE_MAX_CHARS обрезается с видимой пометкой;
    не длиннее — без изменений."""
    line = "Ночь 2026-12-11: НЕ зелёное — " + "x" * (nv.LINE_MAX_CHARS + extra - 30)
    assert len(line) == nv.LINE_MAX_CHARS + extra
    out = nv._clean_line(line)
    assert len(out) <= nv.LINE_MAX_CHARS
    if extra > 0:
        assert out.endswith(nv.CLIP_MARK)
    else:
        assert out == line


# --- разделённый репо: открытая копия вместо ночного прогона ------------------------------------------

CORE = "Vostos007/hollywool-agents-core"
EXPORT_RUN = f"{AGENTS}/actions/workflows/public-export.yml"
PREVIEW_RUN = f"{CORE}/actions"  # любые прогоны вершины копии


def copy_run(run_id, sha, status="completed", conclusion="success", event="push", workflow=1):
    return {"id": run_id, "workflow_id": workflow, "name": f"wf{workflow}",
            "path": f".github/workflows/{'preview' if workflow == 1 else f'wf{workflow}'}.yml", "head_sha": sha, "status": status, "conclusion": conclusion,
            "event": event, "html_url": f"https://github.com/x/actions/runs/{run_id}"}


OPEN = {"tools/a.py": "1" * 40, "docs/open.md": "2" * 40}
COPY_CONF = (f"PUBLIC_REPO={CORE}\nSCHEME=snapshot\nPREFIX=.\n"
             "INCLUDE=tools/a.py\nINCLUDE=public/open.md:docs/open.md\n")


def install_copy(monkeypatch, *, export=None, preview=None, rc=0, copy_files=None, moved=None, mode="100644",
                 conf=COPY_CONF, merged="2026-01-01T00:00:00Z"):
    """Подменный gh для пары репо. moved — вершина закрытой main при повторном чтении."""
    heads = {AGENTS: ["a" * 40, moved or "a" * 40], CORE: ["b" * 40] * 2}
    runs = {EXPORT_RUN: [copy_run(1, "a" * 40)] if export is None else export,
            PREVIEW_RUN: [copy_run(2, "b" * 40)] if preview is None else preview}
    trees = {AGENTS: {"tools/a.py": "1" * 40, "public/open.md": "2" * 40,
                      "secret.md": "3" * 40, nv.SPLIT_CONF: "4" * 40},
             CORE: OPEN if copy_files is None else copy_files}

    def fake_run(argv, timeout=None):
        url = argv[2].removeprefix("repos/")
        repo = "/".join(url.split("/")[:2])
        if rc:
            return rc, "", "gh: отказ"
        if url.endswith("/commits/main"):
            data = {"sha": heads[repo].pop(0), "commit": {"committer": {"date": merged}}}
        elif "/git/trees/" in url:
            # дерево отдаётся только для вершины своего репо; mode — режим файлов открытой копии
            assert url.split("/git/trees/")[1] == {AGENTS: "a", CORE: "b"}[repo] * 40 + "?recursive=1"
            data = {"truncated": False, "tree": [
                {"path": p, "mode": mode if repo == CORE else "100644", "type": "blob", "sha": b}
                for p, b in trees[repo].items()]}
        elif "/git/blobs/" in url:
            data = {"content": base64.b64encode(conf.encode()).decode()}
        else:
            path, _, query = url.partition("/runs?")
            asked = dict(part.split("=") for part in query.split("&"))
            found = [r for r in runs[path] if asked.get("event") in (None, r["event"])]
            size, page = int(asked["per_page"]), int(asked.get("page", 1))
            data = {"workflow_runs": found[(page - 1) * size:page * size]}
        return 0, json.dumps(data), ""

    monkeypatch.setattr(nv, "_run", fake_run)
    return fake_run


def copy_verdict(monkeypatch, **kw):
    install_copy(monkeypatch, **kw)
    return nv._public_copy_component(AGENTS, CORE, nv.BudgetRunner())


def test_public_copy_is_the_live_setting():
    assert LIVE_COPIES == {AGENTS: CORE}


def test_public_copy_green(monkeypatch):
    comp = copy_verdict(monkeypatch)
    assert comp["status"] == nv.STATUS_OK, comp


@pytest.mark.parametrize("kw,status,text", [
    ({"export": [copy_run(1, "a" * 40, conclusion="failure")], "copy_files": {}}, "red", "выгрузка: failure"),
    ({"export": [], "copy_files": {}}, "red", "выгрузка: нет прогона"),
    ({"export": [copy_run(1, "c" * 40)], "copy_files": {}}, "red", "выгрузка: нет прогона"),
    ({"export": [copy_run(1, "a" * 40, "in_progress", None)], "copy_files": {}}, "running", None),
    ({"preview": [copy_run(2, "b" * 40, conclusion="failure")]}, "red", "тесты открытой копии (wf1): failure"),
    ({"preview": [copy_run(2, "b" * 40, event="schedule")]}, "red", "тесты открытой копии: нет прогона"),
    # зелёный PR с большим id не закрывает красный push на той же вершине
    ({"preview": [copy_run(2, "b" * 40, conclusion="failure"),
                  copy_run(9, "b" * 40, event="pull_request")]}, "red", "тесты открытой копии (wf1): failure"),
    ({"preview": [copy_run(2, "b" * 40, "queued", None)]}, "running", None),
    # копию откатили после успешной выгрузки: прогоны зелёные, файлы старые
    ({"copy_files": {**OPEN, "tools/a.py": "9" * 40}}, "red", "расходится с main: файлов 1"),
    ({"copy_files": {"tools/a.py": "1" * 40}}, "red", "расходится с main: файлов 1"),
    ({"copy_files": {**OPEN, "extra.md": "9" * 40}}, "red", "расходится с main: файлов 1"),
    ({"mode": "100755"}, "red", "расходится с main: файлов 2"),
    # main ушла вперёд, пока сторож читал прошлую вершину
    ({"moved": "c" * 40}, "running", None),
    ({"rc": 1}, "unknown", "gh: отказ"),
])
def test_public_copy_not_green(monkeypatch, kw, status, text):
    comp = copy_verdict(monkeypatch, **kw)
    assert comp["status"] == status, comp
    assert text is None or text in comp["detail"]


@pytest.mark.parametrize("export", [[], [copy_run(1, "a" * 40, conclusion="failure")]])
def test_public_copy_is_judged_by_files_not_by_the_export_path(monkeypatch, export):
    """Shopware выгружает таймер сервера: прогон workflow красный, а копия верная."""
    comp = copy_verdict(monkeypatch, export=export)
    assert comp["status"] == nv.STATUS_OK, comp


@pytest.mark.parametrize("second,status", [
    (copy_run(1, "b" * 40, conclusion="failure", workflow=2), nv.STATUS_RED),
    (copy_run(1, "b" * 40, "queued", None, workflow=2), nv.STATUS_RUNNING),
    (copy_run(1, "b" * 40, workflow=2), nv.STATUS_OK),
])
def test_every_workflow_of_the_copy_counts(monkeypatch, second, status):
    comp = copy_verdict(monkeypatch, preview=[copy_run(2, "b" * 40), second])
    assert comp["status"] == status, comp


def test_copy_without_its_test_run_is_red(monkeypatch):
    """Зелёный lint не заменяет тесты, которые перестали запускаться."""
    comp = copy_verdict(monkeypatch, preview=[copy_run(2, "b" * 40, workflow=2)])
    assert comp["status"] == nv.STATUS_RED and "нет прогона" in comp["detail"], comp


def test_public_copy_takes_the_latest_run_of_the_head(monkeypatch):
    comp = copy_verdict(monkeypatch, copy_files={}, export=[copy_run(5, "a" * 40),
                                             copy_run(1, "a" * 40, conclusion="failure")])
    assert "расходится" in comp["detail"] and "выгрузка" not in comp["detail"]


def test_public_copy_push_run_is_not_pushed_off_the_page_by_schedule(monkeypatch):
    newer = [copy_run(n, "b" * 40, event="schedule") for n in range(300, 100, -1)]
    comp = copy_verdict(monkeypatch, preview=[*newer, copy_run(2, "b" * 40)])
    assert comp["status"] == nv.STATUS_OK, comp


def test_failure_on_the_second_page_of_runs_is_red(monkeypatch):
    green = [copy_run(n, "b" * 40, workflow=n - 200) for n in range(300, 200, -1)]
    comp = copy_verdict(monkeypatch, preview=[*green, copy_run(2, "b" * 40, conclusion="failure", workflow=999)])
    assert "wf999" in comp["detail"], comp


@pytest.mark.parametrize("minutes,status", [(5, "running"), (29, "running"), (31, "red"), (-5, "red")])
def test_fresh_merge_waits_for_the_export_timer(monkeypatch, minutes, status):
    merged = (nv._now() - nv.timedelta(minutes=minutes)).isoformat()
    failed = [copy_run(1, "a" * 40, conclusion="failure")]
    assert copy_verdict(monkeypatch, copy_files={}, export=failed, merged=merged)["status"] == status


def test_public_copy_takes_a_manual_export(monkeypatch):
    comp = copy_verdict(monkeypatch, copy_files={}, export=[copy_run(3, "a" * 40, event="workflow_dispatch"),
                                             copy_run(1, "a" * 40, conclusion="failure")])
    assert "расходится" in comp["detail"] and "выгрузка" not in comp["detail"], comp


@pytest.mark.parametrize("green", [True, False])
def test_whole_line_with_the_live_settings(monkeypatch, _tmp_home, green):
    """Настоящие PUBLIC_COPIES и REQUIRED_JOBS от чтения GitHub до итоговой строки."""
    write_night(_tmp_home)
    copy = install_copy(monkeypatch, **({} if green else {"copy_files": {}}))
    make_runner(monkeypatch)
    nightly = nv._run
    monkeypatch.setattr(nv, "_run", lambda argv, timeout=None: (
        copy if argv[0] == "gh" and argv[2].startswith((f"repos/{AGENTS}/", f"repos/{CORE}/"))
        and "/git/ref/heads/main" not in argv[2] and "workflows/nightly.yml/" not in argv[2] and "/actions/runs/101/" not in argv[2]
        else nightly)(argv, timeout))
    monkeypatch.setattr(nv, "PUBLIC_COPIES", LIVE_COPIES)
    monkeypatch.setattr(nv, "REQUIRED_JOBS", LIVE_JOBS)
    line = nv.verdict(NOW)["line"]
    if green:
        assert line == f"Ночь {KEY}: всё зелёное"
    else:
        assert "hollywool-agents (открытая копия): провален: открытая копия hollywool-agents-core расходится с main: файлов 2" in line


def search(monkeypatch, *pages):
    """Поиск по подменным страницам; возвращает итог и команды."""
    left, calls = list(pages), []

    def fake_run(argv, timeout=None):
        calls.append(argv)
        page = left.pop(0)
        return page if isinstance(page, tuple) else (0, page, "")

    monkeypatch.setattr(nv, "_run", fake_run)
    return nv._split_pairs(nv.BudgetRunner()), calls


def test_split_pairs_are_found_on_every_page(monkeypatch):
    (pairs, error), calls = search(
        monkeypatch, split_page({"o/a": "PUBLIC_REPO=o/a-core\nSCHEME=snapshot\n", "o/none": None}, after="X"),
        split_page({"o/b": "SCHEME=snapshot\nPUBLIC_REPO=o/b-core"}))
    assert (pairs, error) == ({"o/a": "o/a-core", "o/b": "o/b-core"}, None)
    assert "after=X" in calls[1] and not any("after=" in str(a) for a in calls[0])


@pytest.mark.parametrize("page,text", [
    ((1, "", "gh: отказ"), "gh: отказ"),
    (split_page({"o/a": "SCHEME=snapshot\n"}), "o/a: "),
    (split_page({"o/a": "PUBLIC_REPO=o/x\nPUBLIC_REPO=o/y\n"}), "o/a: "),
])
def test_split_search_failure_is_said(monkeypatch, page, text):
    (_pairs, error), _calls = search(monkeypatch, page)
    assert text in error


def test_broken_conf_does_not_stop_the_search(monkeypatch):
    """Испорченные настройки названы все, а пары после них, и на следующей странице, найдены."""
    (pairs, error), _calls = search(
        monkeypatch, split_page({"o/a": "SCHEME=snapshot\n", "o/b": "PUBLIC_REPO=o/b-core\n"}, after="X"),
        split_page({"o/c": "", "o/d": "PUBLIC_REPO=o/d-core\n"}))
    assert pairs == {"o/b": "o/b-core", "o/d": "o/d-core"}
    assert "o/a: " in error and "o/c: " in error


def test_broken_conf_is_not_lost_when_the_next_page_fails(monkeypatch):
    (_pairs, error), _calls = search(
        monkeypatch, split_page({"o/a": "SCHEME=snapshot\n"}, after="X"), (1, "", "gh: отказ"))
    assert "o/a: " in error and "gh: отказ" in error


def test_found_pair_is_checked_and_named_apart_from_nightly(monkeypatch, _tmp_home):
    """Разделённый репо проверяется без записи в коде; строка ночного прогона остаётся."""
    write_night(_tmp_home)
    make_runner(monkeypatch)
    monkeypatch.setattr(nv, "_split_pairs", lambda runner: ({SHOPWARE: "o/shop-core"}, None))
    seen = []
    monkeypatch.setattr(nv, "_public_copy_component", lambda repo, copy, runner: (
        seen.append((repo, copy)) or nv._component(nv._copy_name(repo), nv.STATUS_RED, "выгрузка: failure")))
    data = nv.verdict(NOW)
    assert seen == [(SHOPWARE, "o/shop-core")]
    assert component(data, "shopware")["status"] == nv.STATUS_OK
    assert "shopware (открытая копия): провален: выгрузка: failure" in data["line"]


def test_failed_search_is_not_green_and_known_pair_is_still_checked(monkeypatch, _tmp_home):
    write_night(_tmp_home)
    make_runner(monkeypatch)
    monkeypatch.setattr(nv, "PUBLIC_COPIES", LIVE_COPIES)
    monkeypatch.setattr(nv, "_split_pairs", lambda runner: ({}, "gh: отказ"))
    seen = []
    monkeypatch.setattr(nv, "_public_copy_component", lambda repo, copy, runner: (
        seen.append(repo) or nv._component(nv._copy_name(repo), nv.STATUS_OK)))
    line = nv.verdict(NOW)["line"]
    assert seen == [AGENTS]
    assert f"{nv.SPLIT_SEARCH_NAME}: неизвестно: gh: отказ" in line


@pytest.mark.parametrize("scheme", ["SCHEME=subtree\n", ""])  # без SCHEME export.sh берёт subtree
@pytest.mark.parametrize("copy_files,status", [
    ({"a.py": "1" * 40}, nv.STATUS_OK),
    ({"a.py": "9" * 40}, nv.STATUS_RED),
    ({"a.py": "1" * 40, "secret.md": "3" * 40}, nv.STATUS_RED),
])
def test_subtree_copy_is_the_whole_prefix(monkeypatch, copy_files, status, scheme):
    """Новый репо выгружает папку целиком (SCHEME=subtree), списка INCLUDE у него нет."""
    comp = copy_verdict(monkeypatch, copy_files=copy_files,
                        conf=f"# x=y\nPUBLIC_REPO={CORE}\n{scheme}PREFIX=tools\n")
    assert comp["status"] == status, comp


def test_truncated_conf_is_said(monkeypatch):
    page = json.loads(split_page({"o/a": "PUBLIC_REPO=o/a-core\n"}))
    page["data"]["viewer"]["repositories"]["nodes"][0]["object"]["isTruncated"] = True
    (_pairs, error), _calls = search(monkeypatch, json.dumps(page))
    assert "o/a: " in error


def test_search_goes_last_and_known_pair_is_checked_once(monkeypatch, _tmp_home):
    write_night(_tmp_home)
    make_runner(monkeypatch)
    monkeypatch.setattr(nv, "PUBLIC_COPIES", LIVE_COPIES)
    monkeypatch.setattr(nv, "REQUIRED_JOBS", LIVE_JOBS)
    monkeypatch.setattr(nv, "_split_pairs", lambda runner: ({**LIVE_COPIES, "o/new": "o/new-core"}, None))
    monkeypatch.setattr(nv, "_public_copy_component", lambda repo, copy, runner: (
        nv._component(nv._copy_name(repo), nv.STATUS_OK)))
    names = [c["name"] for c in nv.verdict(NOW)["components"]]
    assert names[-2:] == [nv.SPLIT_SEARCH_NAME, "new"]
    assert names[0] == "hollywool-agents (открытая копия)"
    assert names.count("hollywool-agents") == 1
    assert "hollywool-agents" not in names[names.index(nv.SPLIT_SEARCH_NAME):]


def test_changed_copy_of_a_known_repo_is_checked_too(monkeypatch, _tmp_home):
    write_night(_tmp_home)
    make_runner(monkeypatch)
    monkeypatch.setattr(nv, "PUBLIC_COPIES", LIVE_COPIES)
    monkeypatch.setattr(nv, "_split_pairs", lambda runner: ({AGENTS: "example/core"}, None))
    seen = []
    monkeypatch.setattr(nv, "_public_copy_component", lambda repo, copy, runner: (
        seen.append(copy) or nv._component(nv._copy_name(repo), nv.STATUS_OK)))
    nv.verdict(NOW)
    assert seen == [CORE, "example/core"]


def test_directory_in_place_of_the_conf_is_said(monkeypatch):
    """Каталог по этому пути GitHub отдаёт как {}, а отсутствие — как null."""
    page = split_page({"o/a": None}).replace('"object": null', '"object": {}')
    (_pairs, error), _calls = search(monkeypatch, page)
    assert "o/a: " in error


def test_copy_changed_after_the_search_is_not_green(monkeypatch):
    """Настройки сменили копию, пока сторож сверял старую: её совпавшие файлы ничего не значат."""
    comp = copy_verdict(monkeypatch, conf=COPY_CONF.replace(CORE, "example/next"))
    assert comp["status"] == nv.STATUS_UNKNOWN and "example/next" in comp["detail"], comp


def test_search_under_another_account_is_said(monkeypatch):
    page = split_page({}).replace(nv.SPLIT_OWNER, "someone")
    (_pairs, error), _calls = search(monkeypatch, page)
    assert nv.SPLIT_OWNER in error


@pytest.mark.parametrize("outcome", ["failure", "skipped", "missing"])
def test_private_night_cannot_hide_behind_green_copy(monkeypatch, _tmp_home, outcome):
    write_night(_tmp_home)
    runs, jobs = green_runs(), green_jobs()
    if outcome == "missing":
        runs[AGENTS] = []
    else:
        jobs[101][-1]["conclusion"] = outcome
    make_runner(monkeypatch, runs=runs, jobs=jobs)
    monkeypatch.setattr(nv, "REQUIRED_JOBS", LIVE_JOBS)
    monkeypatch.setattr(nv, "PUBLIC_COPIES", LIVE_COPIES)
    monkeypatch.setattr(nv, "_public_copy_component", lambda repo, copy, runner:
                        nv._component(nv._copy_name(repo), nv.STATUS_OK))
    data = nv.verdict(NOW)
    assert component(data, "hollywool-agents")["status"] != nv.STATUS_OK
    assert "всё зелёное" not in data["line"]


@pytest.mark.parametrize("valid", [True, False])
def test_morning_rechecks_reuse_on_current_main(monkeypatch, _tmp_home, valid):
    start, end, night = nv.night_window(NOW)
    path = _tmp_home / ".local/state/hw-night/agents/id-1001" / f"{night}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(dict(night=night, state="reused", repo=AGENTS, head_sha="a"*40,
                                    expected_sha="a"*40, run_id=101, attempt=1)))

    def run(argv):
        if argv[-1] == ".id":
            return 0, "1001", ""
        if argv[-1] == ".sha":
            return 0, "a"*40, ""
        if "runs?branch=main&per_page=1" in argv[2]:
            latest = dict(id=101, run_attempt=1, head_sha="a"*40, head_branch="main",
                          event="workflow_dispatch", status="completed", conclusion="success")
            return 0, json.dumps({"workflow_runs": [latest]}), ""
        if "/attempts/1/jobs" in argv[2]:
            jobs = [dict(job, head_sha="a"*40) for job in green_jobs()[101]]
            if not valid:
                jobs[-1]["conclusion"] = "failure"
            return 0, json.dumps({"jobs": jobs, "total_count": len(jobs)}), ""
        return 0, '{"workflow_runs":[]}', ""

    result = nv._github_component(AGENTS, LIVE_JOBS[AGENTS], start, end, SimpleNamespace(run=run))
    assert (result["status"] == nv.STATUS_OK) is valid


def test_missing_heavy_job_is_red(monkeypatch):
    jobs = green_jobs()
    jobs[103].pop()
    make_runner(monkeypatch, jobs=jobs)
    assert component(nv.verdict(NOW), "hollywool-ru")["detail"] == "нет задания nightly-heavy"


@pytest.mark.parametrize("outcome", ["success", "skipped", "failure", "missing"])
def test_private_batch_requires_full_job(monkeypatch, outcome):
    repo = "Vostos007/example"
    monkeypatch.setattr(nv.dispatch, "batch_jobs", lambda: {repo: ("suite / test",)})
    runs, jobs = green_runs(), green_jobs()
    runs[repo] = [gh_run(repo, 104, IN_WINDOW_AT)]
    jobs[104] = [] if outcome == "missing" else [gh_job("suite / test", outcome)]
    make_runner(monkeypatch, jobs=jobs, runs=runs)
    assert component(nv.verdict(NOW), "example")["status"] == (
        nv.STATUS_OK if outcome == "success" else nv.STATUS_RED)


def test_missing_batch_inventory_is_not_green(monkeypatch):
    def missing():
        raise FileNotFoundError()
    monkeypatch.setattr(nv.dispatch, "batch_jobs", missing)
    make_runner(monkeypatch)
    assert component(nv.verdict(NOW), "nightly inventory")["status"] == nv.STATUS_UNKNOWN


def test_reuse_names_only_the_verified_project(monkeypatch, _tmp_home):
    write_night(_tmp_home)
    make_runner(monkeypatch)
    monkeypatch.setattr(nv.dispatch, "batch_jobs", lambda: {"Vostos007/example": ("suite / test",)})
    monkeypatch.setattr(nv, "_verified_reuse", lambda *args: nv._component("example", nv.STATUS_OK, "reused"))
    line = nv.verdict(NOW)["line"]
    assert "example: без изменений" in line
    assert "hollywool-agents: без изменений" not in line


@pytest.mark.parametrize("missing", ["suite / test (3.12)", "suite / test (3.13)", "suite / security"])
def test_matrix_cannot_hide_a_missing_job(monkeypatch, missing):
    repo = "Vostos007/example"
    required = ("suite / test (3.12)", "suite / test (3.13)", "suite / security")
    monkeypatch.setattr(nv.dispatch, "batch_jobs", lambda: {repo: required})
    runs, jobs = green_runs(), green_jobs()
    runs[repo] = [gh_run(repo, 104, IN_WINDOW_AT)]
    jobs[104] = [gh_job(name, "success") for name in required if name != missing]
    make_runner(monkeypatch, jobs=jobs, runs=runs)
    part = component(nv.verdict(NOW), "example")
    assert part["status"] == nv.STATUS_RED and missing in part["detail"]


# --- CI-1228: batch-режим установленного хоста (HW_NIGHTLY_BATCH) -------------------------------------


@pytest.fixture(autouse=True)
def _batch_env_off(monkeypatch):
    """Batch-режим включается только явной фикстурой: прежние тесты — legacy."""
    monkeypatch.delenv("HW_NIGHTLY_BATCH", raising=False)


@pytest.fixture
def batch_env(monkeypatch, _batch_env_off):
    monkeypatch.setenv("HW_NIGHTLY_BATCH", "1")


BATCH_TIMERS = ("hw-nightly-dispatch.timer", "hw-nightly-dispatch-ru.timer",
                "hw-nightly-dispatch-shopware.timer", "hw-nightly-refresh.timer",
                "hw-run-night.timer",
                "ci-night-shift.timer", "hw-night-verdict.timer",
                "hw-run-duties-check.timer", "hollywool-night-recovery.timer")
BATCH_TIMERS_NAME = "ночные таймеры"


def timers_show(*rows):
    """Блоки `systemctl --user show <таймеры> -p Id -p UnitFileState
    -p ActiveState`: строки (юнит, UnitFileState, ActiveState)."""
    blocks = [f"Id={unit}\nUnitFileState={file_state}\nActiveState={active}"
              for unit, file_state, active in rows]
    return "\n\n".join(blocks) + "\n"


TIMERS_GREEN = timers_show(*[(unit, "enabled", "active") for unit in BATCH_TIMERS])


def with_timers(monkeypatch, runner, *, out=TIMERS_GREEN, rc=0):
    """Вешает на вызовы таймеров свой ответ поверх общего подменного _run."""
    inner = nv._run

    def fake(argv, timeout=None):
        argv = tuple(str(a) for a in argv)
        runner.calls.append(argv)
        if any(str(a).endswith(".timer") for a in argv):
            if rc:
                return rc, "", "systemctl: отказ таймеров"
            return 0, out, ""
        return inner(argv, timeout=timeout)

    monkeypatch.setattr(nv, "_run", fake)
    return runner


def write_report(home: Path, *, date=KEY, dry=False, iterations=0, accepted=0,
                 reverted=0, stop="кандидатов больше нет", mtime=MTIME_FRESH,
                 omit=(), extra_tail=False) -> Path:
    """REPORT.md в настоящем формате tools/hw-run/hw_night.py: шапка с датой
    (меткой dry-run), строки итераций, сводка «итераций/принято/откатов» и итог."""
    path = home / ".local" / "state" / "hw-run" / "night" / KEY / "REPORT.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Ночной цикл hw-run", "",
             f"- дата: {date}" + (" (dry-run: без push и PR)" if dry else ""),
             "- дедлайн: 2026-12-11T06:00:00+01:00"]
    if iterations:
        lines += [f"- итерация 1: сигнатура sig (exit_nonzero, count=3), "
                  f"ветка night/{KEY}-1",
                  "  → принято (PR создан: "
                  "https://github.com/Vostos007/hollywool-agents/pull/9)"]
        lines += ["  → пропуск с остыванием: база красная — 3 упавших на main"]
    if "iter" not in omit:
        lines.append(f"- итераций: {iterations}, принято: {accepted} "
                     f"(PR opened, dry-run simulated), откатов: {reverted}")
    if "stop" not in omit:
        lines.append(f"- итог: {stop}")
    if extra_tail:  # hw_feedback дописывает строки после «итог»
        lines += ["- Night follow-up unavailable. No effect inferred."]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ts = (mtime or MTIME_FRESH).timestamp()
    os.utime(path, (ts, ts))
    return path


def batch_green(monkeypatch, _tmp_home):
    make_runner(monkeypatch)
    monkeypatch.setattr(nv.dispatch, "batch_jobs", lambda: {})
    write_night(_tmp_home)


def test_batch_off_keeps_legacy(monkeypatch, _tmp_home):
    """Без HW_NIGHTLY_BATCH — прежний режим: таймеры не проверяются,
    hw-run-night не читает REPORT.md."""
    write_night(_tmp_home)
    runner = make_runner(monkeypatch)
    data = nv.verdict(NOW)
    assert not any(c["name"] == BATCH_TIMERS_NAME for c in data["components"])
    assert component(data, "hw-run-night")["status"] == nv.STATUS_OK
    assert not any(any(str(a).endswith(".timer") for a in call)
                   for call in runner.calls)


def test_batch_timers_one_call_before_remote(monkeypatch, _tmp_home, batch_env):
    """Одна ограниченная проверка всех таймеров до удалённых вызовов."""
    batch_green(monkeypatch, _tmp_home)
    runner = with_timers(monkeypatch, make_runner(monkeypatch))
    nv.verdict(NOW)
    timer_calls = [c for c in runner.calls
                   if any(str(a).endswith(".timer") for a in c)]
    assert len(timer_calls) == 1
    call = timer_calls[0]
    assert all(unit in call for unit in BATCH_TIMERS)
    assert list(call[call.index("-p") + 1:]) == ["Id", "-p", "UnitFileState",
                                                 "-p", "ActiveState"]
    first_gh = next((i for i, c in enumerate(runner.calls)
                     if c[:2] == ("gh", "api")), len(runner.calls))
    assert runner.calls.index(call) < first_gh


def test_batch_all_green(monkeypatch, _tmp_home, batch_env):
    """Таймеры enabled+active, отчёт чистый — вся ночь зелёная."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_report(_tmp_home, iterations=1, accepted=1)
    data = nv.verdict(NOW)
    assert component(data, BATCH_TIMERS_NAME)["status"] == nv.STATUS_OK
    assert component(data, "hw-run-night")["status"] == nv.STATUS_OK
    assert data["line"] == f"Ночь {KEY}: всё зелёное"


@pytest.mark.parametrize("unit", list(BATCH_TIMERS))
def test_batch_each_required_timer_is_checked(monkeypatch, _tmp_home,
                                              batch_env, unit):
    """Каждый из таймеров обязателен: отключён хоть один — не зелёное
    с именем юнита."""
    batch_green(monkeypatch, _tmp_home)
    rows = [(u, "enabled", "active") for u in BATCH_TIMERS]
    rows = [(unit, "disabled", "active") if u == unit else r
            for u, r in zip(BATCH_TIMERS, rows)]
    with_timers(monkeypatch, make_runner(monkeypatch), out=timers_show(*rows))
    comp = component(nv.verdict(NOW), BATCH_TIMERS_NAME)
    assert comp["status"] == nv.STATUS_RED
    assert unit in comp["detail"]


def test_batch_timer_inactive_is_red(monkeypatch, _tmp_home, batch_env):
    """Таймер есть и enabled, но не активен — красное."""
    batch_green(monkeypatch, _tmp_home)
    rows = [(u, "enabled", "failed" if u == "hw-run-night.timer" else "active")
            for u in BATCH_TIMERS]
    with_timers(monkeypatch, make_runner(monkeypatch), out=timers_show(*rows))
    comp = component(nv.verdict(NOW), BATCH_TIMERS_NAME)
    assert comp["status"] == nv.STATUS_RED
    assert "hw-run-night.timer: ActiveState=failed" in comp["detail"]


def test_batch_timer_missing_unit_is_not_green(monkeypatch, _tmp_home,
                                               batch_env):
    """Юнита нет в ответе — не зелёное (не пропуск молча)."""
    batch_green(monkeypatch, _tmp_home)
    rows = [(u, "enabled", "active") for u in BATCH_TIMERS[1:]]
    with_timers(monkeypatch, make_runner(monkeypatch), out=timers_show(*rows))
    comp = component(nv.verdict(NOW), BATCH_TIMERS_NAME)
    assert comp["status"] != nv.STATUS_OK
    assert "hw-nightly-dispatch.timer" in comp["detail"]


def test_batch_timer_without_props_is_not_green(monkeypatch, _tmp_home,
                                                batch_env):
    """Блок юнита без UnitFileState/ActiveState — не зелёное."""
    batch_green(monkeypatch, _tmp_home)
    body = "\n\n".join(
        f"Id={unit}\nUnitFileState=enabled\nActiveState=active"
        if unit != "ci-night-shift.timer" else f"Id={unit}"
        for unit in BATCH_TIMERS) + "\n"
    with_timers(monkeypatch, make_runner(monkeypatch), out=body)
    comp = component(nv.verdict(NOW), BATCH_TIMERS_NAME)
    assert comp["status"] != nv.STATUS_OK
    assert "ci-night-shift.timer" in comp["detail"]


def test_batch_timers_systemctl_refused_is_unknown(monkeypatch, _tmp_home,
                                                   batch_env):
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch), rc=1)
    comp = component(nv.verdict(NOW), BATCH_TIMERS_NAME)
    assert comp["status"] == nv.STATUS_UNKNOWN


def test_batch_reverted_iteration_is_red_even_when_service_succeeded(
        monkeypatch, _tmp_home, batch_env):
    """Служба вышла чисто, но итерация откатана — красное со счётчиком."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_report(_tmp_home, iterations=2, accepted=1, reverted=1)
    comp = component(nv.verdict(NOW), "hw-run-night")
    assert comp["status"] == nv.STATUS_RED
    assert "откатов: 1" in comp["detail"]


def test_batch_report_missing_after_clean_service_is_missing(
        monkeypatch, _tmp_home, batch_env):
    """Служба зелёная, отчёта нет — «нет данных о ночном запуске», не зелёное."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    comp = component(nv.verdict(NOW), "hw-run-night")
    assert comp["status"] == nv.STATUS_MISSING
    assert comp["detail"] == nv.WORD_NO_NIGHT_DATA


def test_batch_reboot_baseline_red_with_real_report(monkeypatch, _tmp_home,
                                                    batch_env):
    """После перезагрузки метки времени пусты (SYSTEMCTL_NO_START): решает
    настоящий отчёт ночи. Отчёт в реальном формате с красной базой — красное
    с подлинными счётчиками, успех из неоднозначного вывода не выводится."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch,
                make_runner(monkeypatch, systemctl=SYSTEMCTL_NO_START))
    write_report(_tmp_home, iterations=1, accepted=0, reverted=1,
                 stop="кандидатов больше нет")
    comp = component(nv.verdict(NOW), "hw-run-night")
    assert comp["status"] == nv.STATUS_RED
    assert "откатов: 1" in comp["detail"]
    assert "принято: 0" in comp["detail"]


def test_batch_reboot_with_clean_report_is_green(monkeypatch, _tmp_home,
                                                 batch_env):
    """После перезагрузки зелёное берётся только из подлинного отчёта:
    чистый отчёт с нулевыми откатами — зелёное."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch,
                make_runner(monkeypatch, systemctl=SYSTEMCTL_NO_START))
    write_report(_tmp_home)
    data = nv.verdict(NOW)
    assert component(data, "hw-run-night")["status"] == nv.STATUS_OK
    assert data["line"] == f"Ночь {KEY}: всё зелёное"


def test_batch_running_is_preserved(monkeypatch, _tmp_home, batch_env):
    """Ещё идёт — running, отчёт не перебивает."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch,
                                         systemctl=SYSTEMCTL_RUNNING))
    write_report(_tmp_home)
    assert component(nv.verdict(NOW), "hw-run-night")["status"] \
        == nv.STATUS_RUNNING


def test_batch_explicit_failure_is_preserved(monkeypatch, _tmp_home, batch_env):
    """Явный отказ службы — красное, даже если отчёт рисует зелёное."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch,
                                         systemctl=SYSTEMCTL_FAILED))
    write_report(_tmp_home, iterations=1, accepted=1)
    comp = component(nv.verdict(NOW), "hw-run-night")
    assert comp["status"] == nv.STATUS_RED
    assert "Result=failed" in comp["detail"]


def test_batch_daytime_start_report_decides(monkeypatch, _tmp_home, batch_env):
    """Старт вне окна (дневной перезапуск) — не running и не отказ: решает
    отчёт ночи."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch,
                                         systemctl=SYSTEMCTL_DAYTIME))
    write_report(_tmp_home, iterations=1, accepted=1)
    assert component(nv.verdict(NOW), "hw-run-night")["status"] == nv.STATUS_OK


@pytest.mark.parametrize("kw,fragment", [
    ({"dry": True}, "dry-run"),
    ({"stop": "3 неудачи подряд"}, "итог: 3 неудачи подряд"),
    ({"stop": "не успел до дедлайна"}, "итог: не успел до дедлайна"),
])
def test_batch_dry_run_and_partial_stop_is_red(monkeypatch, _tmp_home,
                                               batch_env, kw, fragment):
    """dry-run и частичный итог — красное, даже при службе без отказов."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_report(_tmp_home, iterations=1, accepted=1, **kw)
    comp = component(nv.verdict(NOW), "hw-run-night")
    assert comp["status"] == nv.STATUS_RED
    assert fragment in comp["detail"]


@pytest.mark.parametrize("omit", [("iter",), ("stop",)])
def test_batch_malformed_report_is_unknown(monkeypatch, _tmp_home, batch_env,
                                           omit):
    """Нет сводки или нет итога — отчёт не разобран, не зелёное."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_report(_tmp_home, omit=omit)
    assert component(nv.verdict(NOW), "hw-run-night")["status"] \
        == nv.STATUS_UNKNOWN


def test_batch_tail_after_stop_does_not_break_green(monkeypatch, _tmp_home,
                                                    batch_env):
    """hw_feedback дописывает строки после «итог» — разбор не ломается."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_report(_tmp_home, iterations=1, accepted=1, extra_tail=True)
    assert component(nv.verdict(NOW), "hw-run-night")["status"] == nv.STATUS_OK


def test_batch_contradictory_counts_is_unknown(monkeypatch, _tmp_home,
                                               batch_env):
    """принято + откатов > итераций — противоречивые счётчики, не зелёное."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_report(_tmp_home, iterations=1, accepted=1, reverted=1)
    comp = component(nv.verdict(NOW), "hw-run-night")
    assert comp["status"] == nv.STATUS_UNKNOWN
    assert "счётчики" in comp["detail"]


def test_batch_report_wrong_date_is_unknown(monkeypatch, _tmp_home, batch_env):
    """Дата отчёта не дата ночи (окно в Париже) — не зелёное."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_report(_tmp_home, date="2026-12-10")
    comp = component(nv.verdict(NOW), "hw-run-night")
    assert comp["status"] == nv.STATUS_UNKNOWN
    assert "2026-12-10" in comp["detail"]


def test_batch_report_mtime_outside_night_is_unknown(monkeypatch, _tmp_home,
                                                     batch_env):
    """mtime отчёта вне окна ночи — не зелёное."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_report(_tmp_home, mtime=MTIME_STALE)
    comp = component(nv.verdict(NOW), "hw-run-night")
    assert comp["status"] == nv.STATUS_UNKNOWN


def test_batch_report_symlink_is_unknown(monkeypatch, _tmp_home, batch_env):
    """Отчёт — символьная ссылка: не читается, не зелёное."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    target = _tmp_home / "elsewhere.md"
    target.write_text("- итог: изменений нет\n", encoding="utf-8")
    path = _tmp_home / ".local" / "state" / "hw-run" / "night" / KEY / "REPORT.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    comp = component(nv.verdict(NOW), "hw-run-night")
    assert comp["status"] == nv.STATUS_UNKNOWN


def test_batch_report_directory_is_unknown(monkeypatch, _tmp_home, batch_env):
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    path = _tmp_home / ".local" / "state" / "hw-run" / "night" / KEY / "REPORT.md"
    path.mkdir(parents=True)
    assert component(nv.verdict(NOW), "hw-run-night")["status"] \
        == nv.STATUS_UNKNOWN


def test_batch_report_too_big_is_unknown(monkeypatch, _tmp_home, batch_env):
    """Файл больше жёсткого предела — не читается и не разбирается."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    path = write_report(_tmp_home)
    with path.open("a", encoding="utf-8") as fh:
        fh.write("x" * (nv.NIGHT_REPORT_MAX_BYTES + 1))
    ts = MTIME_FRESH.timestamp()
    os.utime(path, (ts, ts))
    assert component(nv.verdict(NOW), "hw-run-night")["status"] \
        == nv.STATUS_UNKNOWN


def test_batch_unknown_stop_is_never_echoed(monkeypatch, _tmp_home, batch_env):
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_report(_tmp_home, stop="private-detail")
    data = nv.verdict(NOW)
    assert component(data, "hw-run-night")["status"] == nv.STATUS_RED
    assert "private-detail" not in data["line"]


def test_batch_duplicate_timer_is_unknown(monkeypatch, _tmp_home, batch_env):
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch), out=TIMERS_GREEN + TIMERS_GREEN)
    assert component(nv.verdict(NOW), BATCH_TIMERS_NAME)["status"] == nv.STATUS_UNKNOWN


@pytest.mark.parametrize("stop", [
    "baseline pytest timeout (124), deferred until next night", "кандидатов больше нет",
])
def test_unfinished_attempt_requires_followup(monkeypatch, _tmp_home, batch_env, stop):
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_report(_tmp_home, iterations=1, stop=stop)
    result = component(nv.verdict(NOW), "hw-run-night")
    assert result["status"] == nv.STATUS_RED
    assert "незавершённых итераций: 1" in result["detail"]
    if "timeout" in stop:
        assert stop in result["detail"]


def test_regular_duty_failure_survives_reboot(monkeypatch, _tmp_home, batch_env):
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch, systemctl=SYSTEMCTL_NO_START))
    report = write_report(_tmp_home)
    report.write_text(report.read_text().replace("- итераций:", "- регулярные дела: audit (неуспех)\n- итераций:"))
    os.utime(report, (MTIME_FRESH.timestamp(),) * 2)
    assert component(nv.verdict(NOW), "hw-run-night")["status"] == nv.STATUS_RED


# --- CI-1228: run-status.json v1 рядом с REPORT.md ---------------------------------------------------


def write_status(home: Path, *, status="ok", mode="apply",
                 started=IN_WINDOW_AT, finished=LATER_IN_WINDOW_AT,
                 accepted=0, reverted=0, skipped=0, dlq=0, baseline=(),
                 prs=(), error=None, mtime=MTIME_FRESH, perms=0o600,
                 omit=(), extra=None, raw=None) -> Path:
    """run-status.json v1 next to REPORT.md, as the night producer writes it:
    0600, mtime inside the night window. Producer-only fields (pid,
    started_ts, finished_ts, report_path) are present so the reader can show
    it ignores them and never follows the path."""
    payload = {"schema_version": 1, "date": KEY, "night_key": KEY,
               "started_at": started, "finished_at": finished,
               "status": status, "mode": mode, "accepted": accepted,
               "reverted": reverted, "skipped": skipped, "dlq_added": dlq,
               "baseline_red": list(baseline), "prs": list(prs),
               "error": error, "pid": 4242, "started_ts": 1765430000,
               "finished_ts": 1765450000, "report_path": "/etc/passwd"}
    for name in omit:
        payload.pop(name, None)
    if extra:
        payload.update(extra)
    path = home / ".local" / "state" / "hw-run" / "night" / KEY / "run-status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw if raw is not None else json.dumps(payload),
                    encoding="utf-8")
    os.chmod(path, perms)
    os.utime(path, (mtime.timestamp(),) * 2)
    return path


def test_batch_status_json_clean_ok_is_green(monkeypatch, _tmp_home, batch_env):
    """Clean idle ok from valid JSON is green; producer-only fields and
    report_path are ignored."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_status(_tmp_home)
    data = nv.verdict(NOW)
    assert component(data, "hw-run-night")["status"] == nv.STATUS_OK
    assert data["line"] == f"Ночь {KEY}: всё зелёное"
    # hw_night writes timestamps in Europe/Paris.
    write_status(_tmp_home, started="2026-12-11T00:01:00+01:00",
                 finished="2026-12-11T05:30:00+01:00")
    assert component(nv.verdict(NOW), "hw-run-night")["status"] == nv.STATUS_OK


def test_batch_status_json_running_is_outstanding(monkeypatch, _tmp_home,
                                                  batch_env):
    """running without a finish is outstanding: neither green nor red."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_status(_tmp_home, status="running", finished=None)
    assert component(nv.verdict(NOW), "hw-run-night")["status"] \
        == nv.STATUS_RUNNING


def test_batch_status_json_missing_falls_back_to_report(monkeypatch, _tmp_home,
                                                        batch_env):
    """Missing JSON: the legacy REPORT.md reader decides, as before."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_report(_tmp_home, iterations=1, accepted=1)
    assert component(nv.verdict(NOW), "hw-run-night")["status"] == nv.STATUS_OK


def test_batch_status_json_beats_report(monkeypatch, _tmp_home, batch_env):
    """JSON present: the report is not consulted; failed beats a green report."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_status(_tmp_home, status="failed")
    write_report(_tmp_home, iterations=1, accepted=1)
    comp = component(nv.verdict(NOW), "hw-run-night")
    assert comp["status"] == nv.STATUS_RED
    assert "статус: failed" in comp["detail"]


def test_batch_status_json_bad_is_unknown_without_fallback(monkeypatch,
                                                           _tmp_home,
                                                           batch_env):
    """Malformed JSON is unknown even next to a green report: the fallback
    reader runs only on a missing JSON."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_status(_tmp_home, raw="{не json")
    write_report(_tmp_home, iterations=1, accepted=1)
    comp = component(nv.verdict(NOW), "hw-run-night")
    assert comp["status"] == nv.STATUS_UNKNOWN
    assert comp["detail"] == nv.WORD_STATUS_BAD


@pytest.mark.parametrize("systemctl,expected", [
    (SYSTEMCTL_NO_START, nv.STATUS_OK),      # reboot: empty metadata, disk decides
    (SYSTEMCTL_GREEN, nv.STATUS_OK),         # clean live service, disk decides
    (SYSTEMCTL_RUNNING, nv.STATUS_RUNNING),  # live running wins over disk
    (SYSTEMCTL_FAILED, nv.STATUS_RED),       # live failure wins over disk
])
def test_batch_status_json_reboot_and_live_priority(monkeypatch, _tmp_home,
                                                    batch_env, systemctl,
                                                    expected):
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch, systemctl=systemctl))
    write_status(_tmp_home)
    assert component(nv.verdict(NOW), "hw-run-night")["status"] == expected


@pytest.mark.parametrize("kw,fragment", [
    ({"status": "failed"}, "статус: failed"),
    ({"status": "degraded"}, "статус: degraded"),
    ({"skipped": 2}, "пропусков: 2"),
    ({"reverted": 1}, "откатов: 1"),
    ({"dlq": 1}, "в DLQ: 1"),
    ({"baseline": ("упавший тест main",)}, "база красная: 1"),
    ({"error": "секретный сбой продюсера"}, "ошибка ночи"),
])
def test_batch_status_json_trouble_is_red(monkeypatch, _tmp_home, batch_env,
                                          kw, fragment):
    """failed/degraded, skips, rollbacks, DLQ, red baseline and error are
    red; producer texts are never echoed into the line."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_status(_tmp_home, **kw)
    data = nv.verdict(NOW)
    comp = component(data, "hw-run-night")
    assert comp["status"] == nv.STATUS_RED
    assert fragment in comp["detail"]
    assert "секретный сбой" not in data["line"]


@pytest.mark.parametrize("kw", [
    {"raw": "{\"status\": \"ok\""},               # malformed JSON
    {"omit": ("error",)},
    {"omit": ("finished_at",), "status": "running"},
    {"started": "2026-12-11T00:00:00"},
    {"omit": ("schema_version",)},                 # missing version
    {"extra": {"schema_version": True}},           # bool is not a version
    {"extra": {"schema_version": 2}},
    {"extra": {"date": "2026-12-10"}},
    {"extra": {"night_key": "2026-12-10"}},
    {"mode": "dry-run"},
    {"started": BEFORE_WINDOW_AT},                 # outside the night window
    {"finished": AFTER_WINDOW_AT},                 # outside the night window
    {"started": LATER_IN_WINDOW_AT, "finished": IN_WINDOW_AT},  # finish < start
    {"finished": None},                            # success without a finish
    {"status": "running", "finished": LATER_IN_WINDOW_AT},  # running with finish
    {"status": "paused"},
    {"extra": {"accepted": True}},                 # bool is not a counter
    {"extra": {"accepted": -1}},
    {"omit": ("started_at",)},
    {"extra": {"baseline_red": "главная"}},        # not a list
    {"extra": {"prs": [1]}},                       # not a list of strings
    {"extra": {"error": 7}},
])
def test_batch_status_json_schema_holes_are_unknown(monkeypatch, _tmp_home,
                                                    batch_env, kw):
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_status(_tmp_home, **kw)
    assert component(nv.verdict(NOW), "hw-run-night")["status"] \
        == nv.STATUS_UNKNOWN


def test_batch_status_json_file_guards(monkeypatch, _tmp_home, batch_env):
    """Same bounded read as the report: 0600 required, mtime in window, no
    symlink, size limit."""
    batch_green(monkeypatch, _tmp_home)
    with_timers(monkeypatch, make_runner(monkeypatch))
    write_status(_tmp_home, perms=0o644)
    assert component(nv.verdict(NOW), "hw-run-night")["status"] \
        == nv.STATUS_UNKNOWN
    write_status(_tmp_home, mtime=MTIME_STALE)
    assert component(nv.verdict(NOW), "hw-run-night")["status"] \
        == nv.STATUS_UNKNOWN
    path = write_status(_tmp_home)
    path.unlink()
    path.symlink_to(_tmp_home / "elsewhere.json")
    assert component(nv.verdict(NOW), "hw-run-night")["status"] \
        == nv.STATUS_UNKNOWN
    write_status(_tmp_home, raw="{}" + " " * (nv.NIGHT_REPORT_MAX_BYTES + 1))
    assert component(nv.verdict(NOW), "hw-run-night")["status"] \
        == nv.STATUS_UNKNOWN


@pytest.mark.parametrize("change", ["moved", "unknown", "bad_sha", "branch", "wrong_job", "duplicate", "attempt"])
def test_nightly_needs_current_main_and_unambiguous_jobs(monkeypatch, change):
    runs, jobs = green_runs(), green_jobs()
    if change == "moved":
        runs[AGENTS][0]["head_sha"] = "b" * 40
        for job in jobs[101]:
            job["head_sha"] = "b" * 40
    elif change == "bad_sha":
        runs[AGENTS][0].pop("head_sha")
    elif change == "branch":
        runs[AGENTS][0]["head_branch"] = "feature"
    elif change == "wrong_job":
        jobs[101][1]["head_sha"] = "c" * 40
    elif change == "duplicate":
        jobs[101].insert(0, gh_job("full-suite (1/2)", "failure"))
    elif change == "attempt":
        jobs[101][1]["run_attempt"] += 1
    make_runner(monkeypatch, runs=runs, jobs=jobs)
    if change == "unknown":
        original = nv._run
        monkeypatch.setattr(nv, "_run", lambda argv, timeout=None:
                            (1, "", "offline") if argv[2].endswith("/git/ref/heads/main")
                            else original(argv, timeout))
    start, end, _ = nv.night_window(NOW)
    result = nv._github_component(AGENTS, LIVE_JOBS[AGENTS], start, end, nv.BudgetRunner())
    assert result["status"] == nv.STATUS_UNKNOWN
    if change == "moved":
        assert "bbbbbbbb" in result["detail"] and "aaaaaaaa" in result["detail"]


@pytest.mark.parametrize("other_red", [True, False])
def test_morning_discloses_fresh_confirmation_after_failure(monkeypatch, _tmp_home, other_red):
    write_night(_tmp_home)
    jobs = green_jobs()
    jobs[101][1]["steps"] = [{"name": "Nightly flaky recovery", "conclusion": "success"}]
    if other_red:
        jobs[102][1]["conclusion"] = "failure"
    make_runner(monkeypatch, jobs=jobs)
    data = nv.verdict(NOW)
    assert component(data, "hollywool-agents")["detail"] == "recovered"
    assert "hollywool-agents: прошёл после повтора" in data["line"]
    assert ("НЕ зелёное" in data["line"]) == other_red
