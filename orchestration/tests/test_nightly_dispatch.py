"""nightly_dispatch: запуск ночного полного набора (задача E1).

Только внешнее поведение: подменная _run (gh/git не вызываются), подменное
время now, своё XDG_STATE_HOME.
"""
import json
import os
import stat
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))

import nightly_dispatch as nd  # noqa: E402

PARIS = ZoneInfo("Europe/Paris")
REPO_NAME = "Vostos007/hollywool-agents"
RUN_URL = f"https://github.com/{REPO_NAME}/actions/runs/12345"
NIGHT = "2026-12-11"

SHA_A = "a" * 40

NIGHT_2330 = datetime(2026, 12, 10, 23, 30, tzinfo=PARIS)
NIGHT_0100 = datetime(2026, 12, 11, 1, 0, tzinfo=PARIS)

# запуск, созданный gh workflow run в 01:00 Paris (CET = UTC+1): 00:01:30Z
RUN_IN_WINDOW = {
    "databaseId": 12345,
    "headSha": SHA_A,
    "headBranch": "main",
    "createdAt": "2026-12-11T00:01:30Z",
    "status": "in_progress",
    "conclusion": None,
    "url": RUN_URL,
    "attempt": 1,
}


@pytest.fixture(autouse=True)
def _private_state(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(nd, "_home", lambda: home)
    # помощник state_dir() читает путь отсюда; модуль XDG_STATE_HOME не читает
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))


def state_dir() -> Path:
    return Path(os.environ["XDG_STATE_HOME"])


REPO_IDS = {REPO_NAME.lower(): 1001, "someone/hollywool-agents": 2002}


def agents_dir(repo: str = REPO_NAME) -> Path:
    return state_dir() / "hw-night" / "agents" / f"id-{REPO_IDS[repo.lower()]}"


def make_runner(monkeypatch, *, runs=None, on_workflow_run=None, view=None,
                main_sha=SHA_A, workflow_rc=0, sink_rc=0, run_list_rc=0,
                view_rc=0):
    """Подменная _run: маршрутизатор по команде + журнал вызовов."""
    calls = []
    runs = runs if runs is not None else []  # общий объект: тест меняет на лету
    counters = {"workflow_run": 0, "orca": 0}

    def handler(argv):
        if argv[:2] == ("git", "ls-remote"):
            return 0, f"{main_sha}\trefs/heads/main\n", ""
        if argv[:2] == ("gh", "api") and argv[-2:] == ("--jq", ".id"):
            repo_id = REPO_IDS.get(argv[2].removeprefix("repos/").lower())
            return (0, f"{repo_id}\n", "") if repo_id else (1, "", "Not Found")
        if (argv[:2] == ("gh", "api") and any(a.endswith("/dispatches") for a in argv)) \
                or argv[:3] == ("gh", "workflow", "run"):  # старый путь отправки тоже считается
            counters["workflow_run"] += 1
            if on_workflow_run:
                on_workflow_run(runs)
            return workflow_rc, "", ("gh: отказ" if workflow_rc else "")
        if argv[:2] == ("gh", "api") and "/runs?" in argv[2]:
            return run_list_rc, json.dumps(runs), ""
        if argv[:2] == ("gh", "api"):
            return 0, main_sha + "\n", ""
        if argv[:3] == ("gh", "run", "view"):
            if view is None:
                return 99, "", "view не задан"
            return view_rc, json.dumps(view), ""
        if argv[0] == "orca":
            counters["orca"] += 1
            return sink_rc, "", ""
        return 99, "", f"неожиданная команда: {argv}"

    def fake_run(argv, timeout=None):
        argv = tuple(str(a) for a in argv)  # срез кортежа сравнивается с кортежем
        calls.append(argv)
        rc, out, err = handler(argv)
        return rc, out, err

    monkeypatch.setattr(nd, "_run", fake_run)
    return SimpleNamespace(calls=calls, counters=counters, runs=runs)


def unit_argv(home, unit: str = "hw-nightly-dispatch.service") -> list[str]:
    """argv строки ExecStart юнита dispatch, как её соберёт systemd (%h — аргумент)."""
    import re
    text = (REPO / "orchestration" / "systemd-user" / unit).read_text(
        encoding="utf-8")
    line = next(ln for ln in text.splitlines() if ln.startswith("ExecStart="))
    match = re.fullmatch(r"ExecStart=/bin/sh -c '(.*)' (\S+) %h", line)
    assert match, line
    return ["/bin/sh", "-c", match.group(1).replace("$$", "$"), match.group(2), str(home)]


# --- ключ ночи ------------------------------------------------------------------------------------


def test_night_key_2330_and_0100_is_one_night():
    assert nd.night_key(NIGHT_2330) == NIGHT
    assert nd.night_key(NIGHT_0100) == NIGHT


def test_night_key_after_0700_is_today():
    assert nd.night_key(datetime(2026, 12, 11, 7, 30, tzinfo=PARIS)) == NIGHT


# --- dispatch -------------------------------------------------------------------------------------


def test_dispatch_records_run_and_second_night_dispatch_skips(monkeypatch, capsys):
    runs = []
    runner = make_runner(monkeypatch, runs=runs,
                         on_workflow_run=lambda rs: rs.append(dict(RUN_IN_WINDOW)))
    rc = nd.dispatch(NIGHT_0100, poll_budget_s=1.0, poll_interval_s=0.01)
    assert rc == 0
    receipt = json.loads((agents_dir() / f"{NIGHT}.json").read_text(encoding="utf-8"))
    assert receipt["state"] == "dispatched"
    assert receipt["run_id"] == 12345
    assert receipt["night"] == NIGHT and receipt["repo"] == REPO_NAME
    assert receipt["head_sha"] == SHA_A and receipt["expected_sha"] == SHA_A
    assert receipt["url"] == RUN_URL and receipt["attempt"] == 1

    # второй dispatch той же ночи: уже есть квитанция с run_id — не зовёт gh
    rc2 = nd.dispatch(datetime(2026, 12, 11, 2, 0, tzinfo=PARIS))
    assert rc2 == 0
    assert runner.counters["workflow_run"] == 1
    assert "ничего не делаю" in capsys.readouterr().out


def test_dispatch_lost_response_found_by_run_list_without_second_dispatch(monkeypatch):
    runs = []
    # первый dispatch: gh принял команду, но run list не показал запуск
    runner = make_runner(monkeypatch, runs=runs)
    rc = nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01)
    assert rc == 1
    receipt = json.loads((agents_dir() / f"{NIGHT}.json").read_text(encoding="utf-8"))
    assert receipt["state"] == "dispatch_unconfirmed"
    assert receipt["reason"]

    # запуск всё же создался (в окне ночи): повтор находит его по run list
    runs.append(dict(RUN_IN_WINDOW))
    rc2 = nd.dispatch(datetime(2026, 12, 11, 1, 30, tzinfo=PARIS),
                      poll_budget_s=0.05, poll_interval_s=0.01)
    assert rc2 == 0
    assert runner.counters["workflow_run"] == 1  # второго запуска не было
    receipt2 = json.loads((agents_dir() / f"{NIGHT}.json").read_text(encoding="utf-8"))
    assert receipt2["state"] == "dispatched"
    assert receipt2["run_id"] == 12345
    assert receipt2["note"]


def test_dispatch_outside_window_refuses_without_gh(monkeypatch, capsys):
    runner = make_runner(monkeypatch)
    rc = nd.dispatch(datetime(2026, 12, 11, 12, 0, tzinfo=PARIS))
    assert rc == 1
    assert runner.calls == []  # ни одного внешнего вызова
    assert "вне окна" in capsys.readouterr().err


def test_dispatch_unconfirmed_when_run_never_appears(monkeypatch):
    runner = make_runner(monkeypatch, runs=[])
    rc = nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01)
    assert rc == 1
    assert runner.counters["workflow_run"] == 1
    receipt = json.loads((agents_dir() / f"{NIGHT}.json").read_text(encoding="utf-8"))
    assert receipt["state"] == "dispatch_unconfirmed"
    assert "run list" in receipt["reason"]


# --- доставка --------------------------------------------------------------------------------------


# --- права -----------------------------------------------------------------------------------------


def test_state_files_and_dirs_are_private(monkeypatch):
    runs = []
    make_runner(monkeypatch, runs=runs,
                on_workflow_run=lambda rs: rs.append(dict(RUN_IN_WINDOW)))
    old_umask = os.umask(0o022)
    try:
        assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 0
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(agents_dir().stat().st_mode) == 0o700
    assert stat.S_IMODE((agents_dir() / f"{NIGHT}.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((agents_dir() / f"{NIGHT}.lock").stat().st_mode) == 0o600


def test_dispatch_never_sends_twice_after_an_attempt(monkeypatch):
    """Ревью #805: GitHub принял запрос, gh упал, запуск ещё не виден — повтор не шлёт второй."""
    runner = make_runner(monkeypatch, runs=[], workflow_rc=1)
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 1
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 1
    runner.runs.append(dict(RUN_IN_WINDOW))  # запуск стал виден — записывается без отправки
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 0
    assert runner.counters["workflow_run"] == 1


def test_dispatch_rechecks_the_window_right_before_sending(monkeypatch):
    """Ревью #805: старт 06:59, отправка после 07:00 — отказ без запроса."""
    runner = make_runner(monkeypatch, runs=[])
    late = datetime(2026, 12, 11, 7, 0, 5, tzinfo=PARIS)
    start = datetime(2026, 12, 11, 6, 59, tzinfo=PARIS)
    assert nd.dispatch(start, clock=lambda: late, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 0


def test_dispatch_ignores_runs_of_other_branches(monkeypatch):
    """Ревью #805: ручной запуск nightly.yml с другой ветки — не прогон main."""
    other = dict(RUN_IN_WINDOW, headBranch="feature/x", databaseId=777)
    runner = make_runner(monkeypatch, runs=[other],
                         on_workflow_run=lambda runs: runs.append(dict(RUN_IN_WINDOW)))
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 0
    assert runner.counters["workflow_run"] == 1
    assert json.loads((agents_dir() / f"{NIGHT}.json").read_text())["run_id"] == RUN_IN_WINDOW["databaseId"]


# --- ревью #805, раунд 2 ---------------------------------------------------------------------------


def test_dispatch_rechecks_the_window_after_writing_the_marker(monkeypatch):
    """Ревью #805: окно открыто до записи маркера, закрыто после — запрос не уходит,
    маркер не притворяется отправкой."""
    runner = make_runner(monkeypatch, runs=[])
    times = iter([datetime(2026, 12, 11, 5, 29, 59, tzinfo=PARIS),
                  datetime(2026, 12, 11, 5, 30, 0, tzinfo=PARIS)])
    start = datetime(2026, 12, 11, 5, 29, 58, tzinfo=PARIS)
    assert nd.dispatch(start, clock=lambda: next(times),
                       poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 0
    receipt = json.loads((agents_dir() / f"{NIGHT}.json").read_text())
    assert "send_attempted_at" not in receipt and not receipt.get("run_id")


def test_private_write_fsyncs_the_directory(monkeypatch, tmp_path):
    """Ревью #805: после rename каталог тоже сбрасывается на диск."""
    synced_dirs = []
    real_fsync = os.fsync

    def spy(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            synced_dirs.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    nd._write_private(tmp_path / "d" / "x.json", "{}\n")
    assert synced_dirs, "каталог не сброшен на диск после os.replace"


def test_run_list_asks_for_main_and_enough_runs(monkeypatch):
    """Ревью #805: только ветка main, до 100 запусков, адрес по id репозитория."""
    runner = make_runner(monkeypatch, runs=[dict(RUN_IN_WINDOW)])
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 0
    lists = [c for c in runner.calls if c[:2] == ("gh", "api") and "/runs?" in c[2]]
    assert lists
    for call in lists:
        assert call[2].startswith(f"repositories/{REPO_IDS[REPO_NAME.lower()]}/")
        assert "branch=main" in call[2] and "event=workflow_dispatch" in call[2]
        assert "per_page=100" in call[2]


# --- ревью #805, раунд 3 ---------------------------------------------------------------------------


@pytest.mark.parametrize("unit", ["hw-nightly-dispatch.service", "hw-nightly-dispatch-shopware.service", "hw-nightly-dispatch-ru.service"])
def test_unit_refuses_when_release_link_is_missing(unit, tmp_path):
    """Ревью #805: не разрешился симлинк hw-run — юнит падает, а не ищет модуль от cwd."""
    import subprocess
    argv = unit_argv(tmp_path / "home", unit)
    cwd = tmp_path / "cwd"
    (cwd / "orchestration").mkdir(parents=True)
    trap = cwd / "orchestration" / "nightly_dispatch.py"
    trap.write_text("open('ran', 'w').write('x')\n", encoding="utf-8")
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=30)
    assert proc.returncode != 0
    assert not (cwd / "ran").exists()
    # штатный путь: симлинк ведёт в релиз — запускается модуль релиза, не cwd
    release = tmp_path / "release"
    (release / "bin").mkdir(parents=True)
    (release / "orchestration").mkdir()
    (release / "bin" / "hw-run").write_text("", encoding="utf-8")
    marker = tmp_path / "release-ran"
    (release / "orchestration" / "nightly_dispatch.py").write_text(
        f"open({str(marker)!r}, 'w').write('x')\n", encoding="utf-8")
    (tmp_path / "home" / ".local" / "bin").mkdir(parents=True)
    (tmp_path / "home" / ".local" / "bin" / "hw-run").symlink_to(release / "bin" / "hw-run")
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert marker.exists() and not (cwd / "ran").exists()


# --- ревью #805, раунд 4 ---------------------------------------------------------------------------


# --- ревью #805, раунд 5 ---------------------------------------------------------------------------


# --- ревью #805, раунд 7 ---------------------------------------------------------------------------


# --- ревью #805, раунд 8 ---------------------------------------------------------------------------


def test_dispatch_refuses_when_suspend_crosses_into_the_next_night(monkeypatch):
    """Ревью #805: старт 06:59, после приостановки часы показывают 23:01 — окно открыто, но
    это уже следующая ночь; запрос под квитанцией прежней не уходит."""
    runner = make_runner(monkeypatch, runs=[])
    start = datetime(2026, 12, 11, 6, 59, tzinfo=PARIS)
    resumed = datetime(2026, 12, 11, 23, 1, tzinfo=PARIS)
    assert nd.dispatch(start, clock=lambda: resumed,
                       poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 0
    times = iter([datetime(2026, 12, 11, 6, 59, 30, tzinfo=PARIS), resumed])
    runner = make_runner(monkeypatch, runs=[])
    assert nd.dispatch(start, clock=lambda: next(times),
                       poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 0


# --- ревью #805, раунд 9 ---------------------------------------------------------------------------


def test_fork_receipt_does_not_shadow_the_main_repo(monkeypatch):
    """Ревью #805: запуск по форку пишет свою квитанцию, таймер основного всё равно шлёт."""
    fork = "someone/hollywool-agents"
    runner = make_runner(monkeypatch, runs=[],
                         on_workflow_run=lambda runs: runs.append(dict(RUN_IN_WINDOW)))
    assert nd.dispatch(NIGHT_0100, fork, poll_budget_s=0.05, poll_interval_s=0.01) == 0
    assert (agents_dir(fork) / f"{NIGHT}.json").exists()
    assert not (agents_dir() / f"{NIGHT}.json").exists()
    runner.runs.clear()
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 0
    assert runner.counters["workflow_run"] == 2


@pytest.mark.parametrize("bad", ["../x", "a/..", "a/b/c", "a b/c", ""])
def test_bad_repo_name_is_refused_without_gh(monkeypatch, bad):
    runner = make_runner(monkeypatch)
    assert nd.dispatch(NIGHT_0100, bad, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.calls == []


def test_new_state_directories_are_synced_in_their_parents(monkeypatch, tmp_path):
    """Ревью #805: при первом запуске сброшены на диск родители всех новых каталогов."""
    synced = []
    real_fsync = os.fsync

    def spy(fd):
        synced.append(os.readlink(f"/proc/self/fd/{fd}"))
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    target = tmp_path / "a" / "b" / "c"
    nd._mkdir_durable(target)
    assert target.is_dir()
    for parent in (tmp_path, tmp_path / "a", tmp_path / "a" / "b"):
        assert str(parent) in synced


def test_unit_survives_a_home_with_spaces(tmp_path):
    """Ревью #805: %h с пробелом или $ не разбивает и не подставляет путь к hw-run."""
    import subprocess
    home = tmp_path / "my $HOME home"
    release = tmp_path / "release"
    (release / "bin").mkdir(parents=True)
    (release / "orchestration").mkdir()
    (release / "bin" / "hw-run").write_text("", encoding="utf-8")
    marker = tmp_path / "ran"
    (release / "orchestration" / "nightly_dispatch.py").write_text(
        f"open({str(marker)!r}, 'w').write('x')\n", encoding="utf-8")
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".local" / "bin" / "hw-run").symlink_to(release / "bin" / "hw-run")
    proc = subprocess.run(unit_argv(home), capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert marker.exists()


# --- ревью #805, раунд 10 --------------------------------------------------------------------------


def test_dispatch_is_a_single_post_without_metadata_prefetch(monkeypatch):
    """Ревью #805: gh workflow run сначала читает метаданные — отправка одним POST."""
    runner = make_runner(monkeypatch, runs=[],
                         on_workflow_run=lambda runs: runs.append(dict(RUN_IN_WINDOW)))
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 0
    posts = [c for c in runner.calls if c[:2] == ("gh", "api") and "POST" in c]
    assert len(posts) == 1
    assert posts[0][-3:] == (f"repositories/{REPO_IDS[REPO_NAME.lower()]}/actions/workflows/nightly.yml/dispatches",
                             "--raw-field", "ref=main")
    assert not any(c[:3] == ("gh", "workflow", "run") for c in runner.calls)


def test_repo_case_shares_one_receipt(monkeypatch):
    """Ревью #805: GitHub не различает регистр — после отправки под одним написанием
    другое не шлёт второй запрос."""
    runner = make_runner(monkeypatch, runs=[], workflow_rc=1)
    assert nd.dispatch(NIGHT_0100, REPO_NAME.lower(), poll_budget_s=0.05,
                       poll_interval_s=0.01) == 1
    assert nd.dispatch(NIGHT_0100, REPO_NAME, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 1


def test_unreadable_receipt_refuses_without_sending(monkeypatch):
    """Ревью #805: ошибка чтения квитанции — не «отправки не было»."""
    runner = make_runner(monkeypatch, runs=[])
    agents_dir().mkdir(parents=True, exist_ok=True)
    (agents_dir() / f"{NIGHT}.json").write_text("{не json", encoding="utf-8")
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 0
    real = Path.read_text

    def eio(self, *args, **kwargs):
        if self.name == f"{NIGHT}.json":
            raise OSError(5, "Input/output error")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", eio)
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 0


def test_existing_parents_are_synced_too(monkeypatch, tmp_path):
    """Ревью #805: каталог создал соседний процесс без fsync — родители сбрасываются всё равно."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    target = tmp_path / "state" / "hw-night" / "agents" / "x"
    target.mkdir(parents=True)
    synced = []
    real_fsync = os.fsync

    def spy(fd):
        synced.append(os.readlink(f"/proc/self/fd/{fd}"))
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    nd._mkdir_durable(target)
    for parent in (tmp_path, tmp_path / "state", tmp_path / "state" / "hw-night",
                   tmp_path / "state" / "hw-night" / "agents"):
        assert str(parent) in synced


# --- ревью #805, раунд 11 --------------------------------------------------------------------------


@pytest.mark.parametrize("hour,minute,ok", [(23, 0, True), (1, 0, True), (5, 29, True),
                                            (5, 30, False), (6, 59, False), (7, 0, False),
                                            (22, 59, False)])
def test_send_deadline_leaves_margin_before_seven(hour, minute, ok):
    """Ревью #805: задержка сети не уведёт POST за 07:00 — новый запрос только до 05:30."""
    day = 10 if hour >= 22 else 11
    assert nd._may_send(datetime(2026, 12, day, hour, minute, tzinfo=PARIS)) is ok


def test_late_start_records_a_found_run_but_never_sends(monkeypatch):
    """После 05:30 уже созданный запуск ночи ещё записывается, новый POST не уходит."""
    late = datetime(2026, 12, 11, 6, 10, tzinfo=PARIS)
    runner = make_runner(monkeypatch, runs=[])
    assert nd.dispatch(late, clock=lambda: late, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 0
    runner = make_runner(monkeypatch, runs=[dict(RUN_IN_WINDOW)])
    assert nd.dispatch(late, clock=lambda: late, poll_budget_s=0.05, poll_interval_s=0.01) == 0
    assert runner.counters["workflow_run"] == 0


@pytest.mark.parametrize("content", ["{}", "null", "[]", '{"x": 1}'])
def test_receipt_without_fields_refuses_without_sending(monkeypatch, content):
    """Ревью #805: файл квитанции без её полей — не «отправки не было»."""
    runner = make_runner(monkeypatch, runs=[])
    agents_dir().mkdir(parents=True, exist_ok=True)
    (agents_dir() / f"{NIGHT}.json").write_text(content, encoding="utf-8")
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 0


def test_parents_are_synced_up_to_the_root(monkeypatch, tmp_path):
    """Ревью #805: XDG_STATE_HOME в ещё не сброшенном каталоге — fsync до корня ФС."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "srv" / "hw" / "state"))
    synced = []
    real_fsync = os.fsync

    def spy(fd):
        synced.append(os.readlink(f"/proc/self/fd/{fd}"))
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy)
    target = tmp_path / "srv" / "hw" / "state" / "hw-night"
    nd._mkdir_durable(target)
    for parent in target.parents:
        assert str(parent) in synced


# --- ревью #805, раунд 12 --------------------------------------------------------------------------


@pytest.mark.parametrize("mode,ok", [(0o700, True), (0o755, True), (0o1777, False), (0o777, False),
                                     (0o770, False)])
def test_shared_writable_state_base_is_refused(monkeypatch, mode, ok):
    """Ревью #805: в общем каталоге без sticky посторонний переименует hw-night вместе с
    замком и маркером — dispatch отказывает без отправки."""
    runner = make_runner(monkeypatch, runs=[],
                         on_workflow_run=lambda runs: runs.append(dict(RUN_IN_WINDOW)))
    state_dir().mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir(), mode)
    try:
        rc = nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01)
    finally:
        os.chmod(state_dir(), 0o700)
    assert (rc == 0) is ok
    assert runner.counters["workflow_run"] == (1 if ok else 0)


# --- ревью #805, раунд 13 --------------------------------------------------------------------------


def test_receipts_ignore_xdg_state_home(monkeypatch, tmp_path):
    """Ревью #805: ручной запуск с другим XDG_STATE_HOME и таймер видят один маркер."""
    runner = make_runner(monkeypatch, runs=[], workflow_rc=1)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "interactive"))
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    monkeypatch.delenv("XDG_STATE_HOME")
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 1
    assert not (tmp_path / "interactive").exists()


def test_symlinked_state_tree_is_refused(monkeypatch, tmp_path):
    """Ревью #805: база через символическую ссылку (например, в общий каталог) — отказ."""
    runner = make_runner(monkeypatch, runs=[])
    elsewhere = tmp_path / "shared"
    elsewhere.mkdir()
    (nd._home() / ".local").mkdir()
    (nd._home() / ".local" / "state").symlink_to(elsewhere)
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 0


def test_symlinked_base_is_refused_before_anything_is_created(monkeypatch, tmp_path):
    """Ревью #805: при симлинке на общий каталог dispatch ничего в нём не создаёт и не
    меняет права."""
    runner = make_runner(monkeypatch, runs=[])
    shared = tmp_path / "shared"
    (shared / "hw-night").mkdir(parents=True)
    os.chmod(shared / "hw-night", 0o755)
    (nd._home() / ".local").mkdir()
    (nd._home() / ".local" / "state").symlink_to(shared)
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 0
    assert sorted(p.name for p in (shared / "hw-night").iterdir()) == []
    assert stat.S_IMODE((shared / "hw-night").stat().st_mode) == 0o755


def test_writable_base_without_tree_is_refused_before_mkdir(monkeypatch):
    """Ревью #805: база 0777 без hw-night — отказ до создания дерева в ней."""
    runner = make_runner(monkeypatch, runs=[])
    state_dir().mkdir(parents=True)
    os.chmod(state_dir(), 0o777)
    try:
        assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 1
        assert list(state_dir().iterdir()) == []
    finally:
        os.chmod(state_dir(), 0o700)
    assert runner.counters["workflow_run"] == 0


# --- ревью #805, раунд 16 --------------------------------------------------------------------------


def test_renamed_repo_shares_one_receipt(monkeypatch):
    """Ревью #805: переименование репозитория за ночь — тот же id, та же квитанция,
    второго POST нет."""
    REPO_IDS["vostos007/renamed-agents"] = REPO_IDS[REPO_NAME.lower()]
    try:
        runner = make_runner(monkeypatch, runs=[], workflow_rc=1)
        assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 1
        assert nd.dispatch(NIGHT_0100, "Vostos007/renamed-agents", poll_budget_s=0.05,
                           poll_interval_s=0.01) == 1
        assert runner.counters["workflow_run"] == 1
    finally:
        del REPO_IDS["vostos007/renamed-agents"]


def test_unknown_repo_id_refuses_without_sending(monkeypatch):
    runner = make_runner(monkeypatch, runs=[])
    assert nd.dispatch(NIGHT_0100, "nobody/missing", poll_budget_s=0.05,
                       poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 0


def test_planted_lock_symlink_is_refused(monkeypatch, tmp_path):
    """Ревью #805: симлинк вместо файла замка — отказ, а не замок на чужом inode."""
    runner = make_runner(monkeypatch, runs=[])
    agents_dir().mkdir(parents=True, mode=0o700)
    (agents_dir() / f"{NIGHT}.lock").symlink_to(tmp_path / "elsewhere.lock")
    with pytest.raises(OSError):
        nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01)
    assert runner.counters["workflow_run"] == 0


def test_writable_receipts_dir_is_refused(monkeypatch):
    """Ревью #805: в каталог квитанций мог писать посторонний — отказ, не chmod поверх."""
    runner = make_runner(monkeypatch, runs=[])
    agents_dir().mkdir(parents=True, mode=0o700)
    os.chmod(agents_dir(), 0o777)
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 1
    assert runner.counters["workflow_run"] == 0


# --- ревью #805, раунд 17 --------------------------------------------------------------------------


def test_planted_symlink_between_check_and_mkdir_is_not_followed(monkeypatch, tmp_path):
    """Ревью #805: hw-night подменён симлинком после проверки — mkdir по нему не идёт."""
    target = tmp_path / "elsewhere"
    target.mkdir()
    base = nd._home() / ".local" / "state"
    base.mkdir(parents=True, mode=0o700)
    real_mkdir = os.mkdir

    def racing_mkdir(path, mode=0o777):
        if Path(path) == base / "hw-night":
            os.symlink(target, path)  # «посторонний» успел первым
        return real_mkdir(path, mode)

    monkeypatch.setattr(os, "mkdir", racing_mkdir)
    with pytest.raises(FileExistsError):
        nd._mkdir_durable(base / "hw-night" / "agents" / "id-1")
    assert list(target.iterdir()) == []


def test_shopware_unit_dispatches_shopware_and_is_installed(tmp_path):
    """Shopware (15.12): тот же dispatch с --repo Vostos007/shopware, свой таймер в 03:00 (не вместе с hollywool-agents на одном хосте),
    установщик ставит и включает его, не теряя прежние таймеры."""
    argv = unit_argv(tmp_path, "hw-nightly-dispatch-shopware.service")
    assert argv[2].rstrip().endswith("dispatch --repo Vostos007/shopware"), argv[2]
    assert "--repo" not in unit_argv(tmp_path)[2]
    units = REPO / "orchestration" / "systemd-user"
    timer = (units / "hw-nightly-dispatch-shopware.timer").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 03:00:00 Europe/Paris" in timer
    assert "Unit=hw-nightly-dispatch-shopware.service" in timer and "Persistent=false" in timer
    install = (units / "install_night_agents.sh").read_text(encoding="utf-8")
    for line in ("install_unit hw-nightly-dispatch.service",
                 "install_unit hw-nightly-dispatch.timer",
                 "install_unit hw-night-verdict.service",
                 "install_unit hw-night-verdict.timer",
                 "systemctl --user enable --now hw-night-verdict.timer",
                 "install_unit hw-nightly-dispatch-shopware.service",
                 "install_unit hw-nightly-dispatch-shopware.timer",
                 "systemctl --user enable --now hw-nightly-dispatch-shopware.timer"):
        assert line in install
    assert install.count("systemctl --user enable --now hw-nightly-dispatch.timer") == 1


def test_ru_night_single_dispatch(tmp_path):
    units = REPO / "orchestration" / "systemd-user"
    name = "hw-nightly-dispatch-ru"
    argv = unit_argv(tmp_path, name + ".service")
    assert argv[2].endswith("dispatch --repo Vostos007/hollywool-ru")
    timer = (units / (name + ".timer")).read_text().splitlines()
    assert [s for s in timer if s.startswith("OnCalendar=")] == [
        "OnCalendar=*-*-* 00:15:00 Europe/Paris"
    ]
    assert "Persistent=false" in timer
    assert "Unit=" + name + ".service" in timer
    installer = (units / "install_night_agents.sh").read_text()
    for suffix in (".service", ".timer"):
        assert installer.count("install_unit " + name + suffix) == 1
    assert installer.count("systemctl --user enable --now " + name + ".timer") == 1


@pytest.mark.parametrize("case", ["green", "changed", "failed", "skipped", "missing", "newer", "retry", "offline"])
def test_dispatch_verified_unchanged_main(monkeypatch, case):
    old = nd._receipt_from_run("2026-12-10", REPO_NAME, RUN_IN_WINDOW, SHA_A, NIGHT_0100)
    nd._write_json_private(agents_dir() / "2026-12-10.json", old)
    state = make_runner(monkeypatch, main_sha="b" * 40 if case == "changed" else SHA_A,
                        on_workflow_run=lambda runs: runs.append(RUN_IN_WINDOW))
    base = nd._run

    def fake(argv, timeout=None):
        if "runs?branch=main" in argv[2]:
            if case == "offline":
                return 1, "", "offline"
            latest = dict(id=12346 if case == "newer" else 12345, run_attempt=2 if case == "retry" else 1,
                          head_sha=SHA_A, head_branch="main", event="workflow_dispatch", status="completed",
                          conclusion="failure" if case == "failed" else "success")
            return 0, json.dumps({"workflow_runs": [latest]}), ""
        if "/attempts/1/jobs" in argv[2]:
            jobs = [dict(name=name, head_sha=SHA_A, status="completed", conclusion="success")
                    for name in nd.AGENTS_JOBS]
            if case == "missing":
                jobs.pop()
            if case == "skipped":
                jobs[-1]["conclusion"] = "skipped"
            return 0, json.dumps({"jobs": jobs, "total_count": len(jobs)}), ""
        return base(argv, timeout)

    monkeypatch.setattr(nd, "_run", fake)
    assert nd.dispatch(NIGHT_0100, poll_interval_s=0, poll_budget_s=1) == 0
    receipt = json.loads((agents_dir() / f"{NIGHT}.json").read_text())
    assert receipt["state"] == ("reused" if case == "green" else "dispatched")
    assert state.counters["workflow_run"] == int(case != "green")


def test_batch_inventory_and_isolated_failures(monkeypatch, tmp_path):
    monkeypatch.setattr(nd, "_home", lambda: tmp_path)
    monkeypatch.setenv("HW_NIGHTLY_BATCH", "1")
    path = tmp_path / ".config/hw-run/nightly-repos.json"
    path.parent.mkdir(parents=True)
    with pytest.raises(OSError):
        nd.batch_jobs()
    for name in ("../escape", "elsewhere/example", REPO_NAME):
        nd._write_json_private(path, {name: "suite / test"})
        with pytest.raises(ValueError):
            nd.batch_jobs()
    targets = {"Vostos007/one": "suite / test", "Vostos007/two": "suite / rules"}
    nd._write_json_private(path, targets)
    calls = []

    def fake(now, repo, **kwargs):
        calls.append(repo)
        if repo == REPO_NAME or repo.endswith("/one"):
            raise OSError()
        return 0

    monkeypatch.setattr(nd, "dispatch", fake)
    assert nd.main(["dispatch"]) == 1
    assert calls == [REPO_NAME, *targets]
    path.chmod(0o644)
    with pytest.raises(ValueError):
        nd.batch_jobs()
    monkeypatch.delenv("HW_NIGHTLY_BATCH")
    assert nd.batch_jobs() == {}


def test_reuse_matches_private_repo_and_exact_recipe():
    repo = "Vostos007/example"
    receipt = nd._receipt_from_run("2026-12-10", repo, RUN_IN_WINDOW, SHA_A, NIGHT_0100)

    steps = []

    def fake(argv):
        latest = dict(id=12345, run_attempt=1, head_sha=SHA_A, head_branch="main",
                      event="workflow_dispatch", status="completed", conclusion="success")
        job = dict(name="suite / test", head_sha=SHA_A, status="completed", conclusion="success", steps=steps)
        return 0, json.dumps({"workflow_runs": [latest], "jobs": [job], "total_count": 1}), ""

    args = ("repositories/42", SHA_A, receipt, fake)
    assert nd.verified_unchanged_run(*args, repo, ("suite / test",))
    assert not nd.verified_unchanged_run(*args, REPO_NAME, ("suite / test",))
    assert not nd.verified_unchanged_run(*args, repo, ("suite / rules",))
    steps.append({"name": "Nightly flaky recovery", "conclusion": "skipped"})
    assert nd.verified_unchanged_run(*args, repo, ("suite / test",))
    steps[0]["conclusion"] = "success"
    assert not nd.verified_unchanged_run(*args, repo, ("suite / test",))


def test_batch_matrix_requires_distinct_named_legs(monkeypatch, tmp_path):
    monkeypatch.setattr(nd, "_home", lambda: tmp_path)
    monkeypatch.setenv("HW_NIGHTLY_BATCH", "1")
    path = tmp_path / ".config/hw-run/nightly-repos.json"
    path.parent.mkdir(parents=True)
    jobs = ["suite / test (3.12)", "suite / test (3.13)", "suite / security"]
    repo = "Vostos007/example"
    nd._write_json_private(path, {repo: jobs})
    assert nd.batch_jobs() == {repo: tuple(jobs)}
    for invalid in ([], [None], [jobs[0], jobs[0]], ["suite / test (*)"], "suite / ", {}):
        nd._write_json_private(path, {repo: invalid})
        with pytest.raises(ValueError):
            nd.batch_jobs()


@pytest.mark.parametrize("case", ["green", "failed", "partial", "newer", "push", "prior-day", "changed"])
def test_daytime_full_dispatch_only_reused_with_exact_coverage(monkeypatch, case):
    day = dict(RUN_IN_WINDOW, databaseId=12000, status="completed",
               createdAt="2026-12-09T15:00:00Z" if case == "prior-day" else "2026-12-10T15:00:00Z",
               conclusion="failure" if case == "failed" else "success")
    state = make_runner(monkeypatch, runs=[day], main_sha="b" * 40 if case == "changed" else SHA_A,
                        on_workflow_run=lambda runs: runs.append(RUN_IN_WINDOW))
    base = nd._run

    def fake(argv, timeout=None):
        if "runs?branch=main" in argv[2]:
            latest = dict(id=12001 if case == "newer" else 12000, run_attempt=1,
                          head_sha=SHA_A, head_branch="main", event="push" if case == "push" else "workflow_dispatch",
                          status="completed", conclusion="success")
            return 0, json.dumps({"workflow_runs": [latest]}), ""
        if "/attempts/1/jobs" in argv[2]:
            jobs = [dict(name=name, head_sha=SHA_A, status="completed", conclusion="success")
                    for name in nd.AGENTS_JOBS]
            if case == "partial":
                jobs.pop()
            return 0, json.dumps({"jobs": jobs, "total_count": len(jobs)}), ""
        return base(argv, timeout)

    monkeypatch.setattr(nd, "_run", fake)
    assert nd.dispatch(NIGHT_0100, poll_interval_s=0, poll_budget_s=1) == 0
    receipt = json.loads((agents_dir() / f"{NIGHT}.json").read_text())
    assert (receipt["state"], receipt["run_id"]) == (
        ("reused", 12000) if case == "green" else ("dispatched", 12345))
    assert state.counters["workflow_run"] == int(case != "green")


def _heavy_pool():
    return [{"id": n, "name": f"hw-ci-agents-{n}", "busy": False, "status": "online",
             "labels": [{"name": label} for label in ("self-hosted", "hw-ci", "hw-ci-agents")]}
            for n in (1, 2, 3)]


def test_dispatch_with_complete_spare_pool(monkeypatch):
    runner = make_runner(monkeypatch, runs=[], on_workflow_run=lambda runs: runs.append(dict(RUN_IN_WINDOW)))
    original = nd._run

    def serve(args, timeout):
        if "/actions/runners?" in args[-1]:
            return 0, json.dumps({"total_count": 3, "runners": _heavy_pool()}), ""
        return original(args, timeout=timeout)

    monkeypatch.setattr(nd, "_run", serve)
    monkeypatch.setattr(nd.time, "time", lambda: 1700000000)
    assert nd.dispatch(NIGHT_0100, poll_budget_s=0.05, poll_interval_s=0.01) == 0
    post, = [c for c in runner.calls if "POST" in c]
    assert post[-4:] == ("--raw-field", "ref=main", "--raw-field", f"inputs[idle_pool]={SHA_A}:1700000000")


@pytest.mark.parametrize("change", [{"busy": True}, {"busy": 0}, {"status": "offline"},
                                     {"name": "hw-ci-agents-fast-1"}, {"labels": []}, {"id": 1}])
def test_no_idle_hint_on_missing_capacity(monkeypatch, change):
    rows = _heavy_pool()
    rows[-1].update(change)
    monkeypatch.setattr(nd, "_run", lambda *a, **k: (0, json.dumps({"total_count": 3, "runners": rows}), ""))
    assert not nd._idle_pool_hint(nd.DEFAULT_REPO, "repositories/123", SHA_A)


def test_no_hint_on_partial_listing_or_api_failure(monkeypatch):
    for response in [(0, "null", ""), (1, "", ""),
                     (0, json.dumps({"total_count": 4, "runners": _heavy_pool()}), ""),
                     (0, json.dumps({"total_count": 4, "runners": _heavy_pool() + _heavy_pool()[:1]}), "")]:
        monkeypatch.setattr(nd, "_run", lambda *a, **k: response)
        assert not nd._idle_pool_hint(nd.DEFAULT_REPO, "repositories/123", SHA_A)


# --- refresh: main ушёл вперёд после прогона -------------------------------------------

SHA_B = "b" * 40
GREEN = {**RUN_IN_WINDOW, "status": "completed", "conclusion": "success"}
NEWER = {**RUN_IN_WINDOW, "databaseId": 77777, "headSha": SHA_B, "createdAt": "2026-12-11T01:31:00Z"}
NIGHT_0230 = datetime(2026, 12, 11, 2, 30, tzinfo=PARIS)


def receipt_file():
    return agents_dir() / f"{NIGHT}.json"


def seed(monkeypatch, run=GREEN, main_sha=SHA_B, **kw):
    r = make_runner(monkeypatch, runs=[run], main_sha=main_sha, **kw)
    agents_dir().mkdir(parents=True, mode=0o700)
    nd._write_json_private(receipt_file(), nd._receipt_from_run(NIGHT, REPO_NAME, run, SHA_A, NIGHT_0100))
    return r


def go(now=NIGHT_0230, **kw):
    return nd.refresh(now, REPO_NAME, poll_budget_s=0, poll_interval_s=0, **kw)


def done(run_id, letter, hhmm="01:30"):
    return {**GREEN, "databaseId": run_id, "headSha": letter * 40, "createdAt": f"2026-12-11T{hhmm}:00Z"}


def state_count():
    return json.loads((agents_dir() / f"{NIGHT}.refresh.json").read_text())["count"]


@pytest.mark.parametrize("conclusion", ["success", "failure"])
def test_refresh_dispatches_once_for_a_moved_main(monkeypatch, conclusion):
    r = seed(monkeypatch, {**GREEN, "conclusion": conclusion}, on_workflow_run=lambda runs: runs.append(NEWER))
    assert go() == 0
    saved = json.loads(receipt_file().read_text())
    assert (saved["run_id"], saved["head_sha"], state_count()) == (77777, SHA_B, 1)
    assert go() == 0   # новый прогон ещё идёт
    assert r.counters["workflow_run"] == 1


@pytest.mark.parametrize("change", [
    {"main_sha": SHA_A},
    {"main_sha": SHA_A, "run": {**GREEN, "conclusion": "failure"}},
    {"run": RUN_IN_WINDOW},
])
def test_refresh_leaves_checked_red_and_running_nights_alone(monkeypatch, change):
    r = seed(monkeypatch, **change)
    before = receipt_file().read_bytes()
    assert go() == 0
    assert r.counters["workflow_run"] == 0 and receipt_file().read_bytes() == before


@pytest.mark.parametrize("now", [datetime(2026, 12, 11, 5, 30, tzinfo=PARIS),
                                 datetime(2026, 12, 11, 12, 0, tzinfo=PARIS)])
def test_refresh_never_sends_late_or_by_day(monkeypatch, now):
    r = seed(monkeypatch)
    assert go(now) == 0 and r.counters["workflow_run"] == 0


def test_refresh_reports_the_carry_over(monkeypatch, capsys):
    seed(monkeypatch)
    assert go(datetime(2026, 12, 11, 5, 30, tzinfo=PARIS)) == 0
    assert "следующую ночь" in capsys.readouterr().out


@pytest.mark.parametrize("rc", [0, 1])
def test_refresh_sends_nothing_while_a_request_is_unseen(monkeypatch, rc):
    """main ходит B → C → B, запуск не виден: уходит один запрос, прежняя квитанция цела."""
    seed(monkeypatch)
    before, sent = receipt_file().read_bytes(), 0
    for letter in "bcb":
        r = make_runner(monkeypatch, runs=[GREEN], main_sha=letter * 40, workflow_rc=rc)
        go()
        sent += r.counters["workflow_run"]
    assert sent == 1 and receipt_file().read_bytes() == before


def test_refresh_counts_the_commit_github_really_took(monkeypatch):
    """Прочитали B, GitHub запустил C, ответ потерян: C второй раз не запускается."""
    seed(monkeypatch, workflow_rc=1)
    assert go() == 1
    r = make_runner(monkeypatch, runs=[GREEN, done(77777, "c")], main_sha="c" * 40)
    assert go() == 0 and r.counters["workflow_run"] == 0


def test_refresh_is_bounded_when_every_answer_is_lost(monkeypatch):
    r = seed(monkeypatch)
    for step in range(8):
        go(datetime(2026, 12, 11, 1, 0, tzinfo=PARIS) + step * nd.REFRESH_LOST_AFTER)
    assert r.counters["workflow_run"] == nd.MAX_REFRESHES


def test_refresh_older_run_does_not_confirm_the_request(monkeypatch):
    seed(monkeypatch)
    assert go() == 1
    r = make_runner(monkeypatch, runs=[GREEN, done(12346, "d", "01:05")], main_sha=SHA_B)
    assert go(datetime(2026, 12, 11, 2, 50, tzinfo=PARIS)) == 0 and r.counters["workflow_run"] == 0


def test_refresh_partial_list_does_not_bring_back_an_old_receipt(monkeypatch):
    seed(monkeypatch, main_sha="c" * 40, workflow_rc=1)
    nd._write_json_private(receipt_file(), nd._receipt_from_run(NIGHT, REPO_NAME, done(777777, "b"), SHA_B, NIGHT_0100))
    assert go() == 1 and json.loads(receipt_file().read_text())["run_id"] == 777777


def test_refresh_does_not_repeat_an_older_checked_commit(monkeypatch):
    r = seed(monkeypatch, main_sha=SHA_A)
    r.runs.append(done(77777, "b"))
    assert go() == 0 and r.counters["workflow_run"] == 0


@pytest.mark.parametrize("receipt", [None, "unconfirmed"])
def test_refresh_finds_the_first_run_without_a_good_receipt(monkeypatch, receipt):
    r = seed(monkeypatch, on_workflow_run=lambda runs: runs.append(NEWER))
    receipt_file().unlink()
    if receipt:
        nd._write_json_private(receipt_file(), nd._unconfirmed_receipt(NIGHT, REPO_NAME, SHA_A, NIGHT_0100, "x"))
    assert go() == 0 and r.counters["workflow_run"] == 1
    assert json.loads(receipt_file().read_text())["run_id"] == 77777


def test_refresh_broken_state_sends_nothing(monkeypatch):
    r = seed(monkeypatch)
    nd._write_json_private(agents_dir() / f"{NIGHT}.refresh.json", {
        "night": NIGHT, "repo": REPO_NAME, "state": "refresh", "count": "x"})
    assert go() == 1 and r.counters["workflow_run"] == 0


def test_refresh_does_not_wait_for_a_busy_night(monkeypatch, capsys):
    r = seed(monkeypatch)
    monkeypatch.setattr(nd, "_in_window", lambda now: True)
    monkeypatch.setattr(nd, "night_key", lambda now: NIGHT)
    with nd._lock(agents_dir() / f"{NIGHT}.lock"):
        assert nd.main(["refresh", "--repo", REPO_NAME]) == 0
    assert "занята" in capsys.readouterr().out and r.counters["workflow_run"] == 0


def test_refresh_adopts_a_run_found_later(monkeypatch):
    r = seed(monkeypatch)
    assert go() == 1   # отправлено, но запуск не виден
    r.runs.append(NEWER)
    assert go() == 0
    saved = json.loads(receipt_file().read_text())
    assert (saved["run_id"], state_count(), r.counters["workflow_run"]) == (77777, 1, 1)


def test_refresh_without_first_run_does_nothing(monkeypatch):
    r = make_runner(monkeypatch, runs=[], main_sha=SHA_B)
    assert go() == 0 and r.counters["workflow_run"] == 0


def test_refresh_after_a_reused_night(monkeypatch):
    r = seed(monkeypatch, on_workflow_run=lambda runs: runs.append(NEWER))
    saved = json.loads(receipt_file().read_text())
    nd._write_json_private(receipt_file(), {**saved, "state": "reused"})
    r.runs.clear()
    assert go() == 0 and json.loads(receipt_file().read_text())["run_id"] == 77777


def test_refresh_one_failing_project_does_not_stop_the_rest(monkeypatch):
    seen = []

    def fake(now, repo, clock=None):
        seen.append(repo)
        if repo == "a/b":
            raise OSError("x")
        return 0

    monkeypatch.setattr(nd, "refresh", fake)
    assert nd.main(["refresh", "--repo", "a/b", "--repo", "c/d"]) == 1 and sorted(seen) == ["a/b", "c/d"]


def test_refresh_slow_project_does_not_hold_the_others(monkeypatch):
    import threading
    second = threading.Event()

    def fake(now, repo, clock=None):
        if repo == "a/b":
            return 0 if second.wait(10) else 1
        second.set()
        return 0

    monkeypatch.setattr(nd, "refresh", fake)
    assert nd.main(["refresh", "--repo", "a/b", "--repo", "c/d"]) == 0


def test_refresh_defaults_to_the_agents_repo(monkeypatch):
    seen = []
    monkeypatch.setattr(nd, "refresh", lambda now, repo, clock=None: seen.append(repo) or 0)
    assert nd.main(["refresh"]) == 0 and seen == [nd.DEFAULT_REPO]


def test_refresh_unit_covers_the_three_projects(tmp_path):
    units = REPO / "orchestration" / "systemd-user"
    command = unit_argv(tmp_path, "hw-nightly-refresh.service")[2]
    assert command.endswith("refresh --repo Vostos007/hollywool-agents --repo Vostos007/shopware "
                            "--repo Vostos007/hollywool-ru")
    installer = (units / "install_night_agents.sh").read_text(encoding="utf-8")
    assert "enable --now hw-nightly-refresh.timer" in installer


def test_refresh_creates_nothing_through_a_symlinked_base(monkeypatch, tmp_path):
    runner = make_runner(monkeypatch, runs=[GREEN], main_sha=SHA_B)
    shared = tmp_path / "shared"
    shared.mkdir()
    (nd._home() / ".local").mkdir()
    (nd._home() / ".local" / "state").symlink_to(shared)
    assert go() == 1
    assert runner.counters["workflow_run"] == 0
    assert list(shared.iterdir()) == []
