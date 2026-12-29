"""Реестр регулярных дел и сторож просрочек (hw_duties, задача TruthSource #189).

Только внешнее поведение: реестр на входе → тревоги/запуски на выходе; время —
подставное; сток — подставной скрипт, пишущий сообщения в файл. Настоящие стоки
(orca) и сеть не вызываются. Все имена вымышленные.
Ревью job-20261229T182739-28a846 (круг 3, п.4): замок стока — без следования
симлинкам, без блокировки на FIFO, ожидание не выходит за рубеж срока.
"""

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_duties  # noqa: E402
import hw_run  # noqa: E402

PARIS = ZoneInfo("Europe/Paris")
DAY = 86400
HOUR = 3600


def ts(*args) -> float:
    return datetime(*args, tzinfo=PARIS).timestamp()


NOON = ts(2026, 12, 1, 12, 0)        # вне ночного окна
NIGHT = ts(2026, 12, 1, 23, 0)       # внутри окна 22:00–07:00
MORNING = ts(2026, 12, 2, 8, 0)      # после окна: отложенное уходит утром


@pytest.fixture(autouse=True)
def _private_duties_state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    # замок стока — в tmp: тесты не трогают настоящий ~/.local/state
    monkeypatch.setattr(hw_duties, "sink_lock_path",
                        lambda: tmp_path / "duties" / "sink.lock")
    fake_root = tmp_path / "repo-root"  # каталог запуска дел существует, но пустой
    fake_root.mkdir()
    monkeypatch.setattr(hw_duties, "REPO_ROOT", fake_root)


def duty(name="alpha", every="1d", **over):
    entry = {"name": name, "every": every, "command": ["true"]}
    entry.update(over)
    return entry


def write_registry(tmp_path, duties, sink=None, accumulators=None) -> Path:
    path = tmp_path / "duties.yaml"
    doc = {"sink": sink if sink is not None else {"cmd": ["true"]}, "duties": duties}
    if accumulators is not None:
        doc["accumulators"] = accumulators
    path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    return path


def st(name="alpha", **over) -> dict:
    """Состояние дела по умолчанию: успешный запуск только что."""
    base = {"last_started": NOON, "last_finished": NOON, "last_rc": 0,
            "last_timeout": False, "last_ok": True, "last_success": NOON}
    base.update(over)
    return {name: base}


def failing_state(name="alpha", **over) -> dict:
    """Дело час назад упало (код 2); последний успех 47 ч назад — ещё не просрочено."""
    base = {"last_started": NOON - HOUR, "last_finished": NOON - HOUR, "last_rc": 2,
            "last_timeout": False, "last_ok": False, "last_success": NOON - 47 * HOUR}
    base.update(over)
    return {name: base}


def sink_script(tmp_path) -> str:
    """Подставной сток: дописывает полученное сообщение строкой в лог."""
    script = tmp_path / "sink.sh"
    script.write_text("#!/bin/sh\nprintf '%s\\n' \"$1\" >> \"$0.log\"\n", encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def sink_lines(tmp_path) -> list[str]:
    log = tmp_path / "sink.sh.log"
    if not log.exists():
        return []
    return log.read_text(encoding="utf-8").splitlines()


def install_orca(tmp_path, monkeypatch, comment="заметка владельца", show_rc=0,
                 show_out=None) -> Path:
    """Подставной orca в начале PATH: show отвечает заданным выводом и кодом,
    каждая команда (show и set) дописывает свой argv JSON-строкой в лог."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(exist_ok=True)
    if show_out is None:
        show_out = json.dumps({"result": {"worktree": {"comment": comment}}})
    show_file = tmp_path / "orca-show.out"
    show_file.write_text(show_out, encoding="utf-8")
    log = tmp_path / "orca-argv.jsonl"
    script = bin_dir / "orca"
    script.write_text("\n".join([
        "#!/usr/bin/env python3",
        "import json, sys",
        f"with open({json.dumps(str(log))}, 'a', encoding='utf-8') as f:",
        "    f.write(json.dumps(sys.argv[1:], ensure_ascii=False) + chr(10))",
        "if sys.argv[1:3] == ['worktree', 'show']:",
        f"    sys.stdout.write(open({json.dumps(str(show_file))}, encoding='utf-8').read())",
        f"    sys.exit({show_rc})",
        "sys.exit(0)",
    ]) + "\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return log


def orca_calls(tmp_path) -> list[list[str]]:
    """argv всех вызовов подставного orca в порядке поступления."""
    log = tmp_path / "orca-argv.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def orca_set_comments(tmp_path) -> list[str]:
    """Что подставной orca получил в --comment вызовами worktree set."""
    return [c[c.index("--comment") + 1] for c in orca_calls(tmp_path)
            if c[:2] == ["worktree", "set"]]


def alerts_state(tmp_path) -> dict:
    return json.loads((tmp_path / "sd" / "alerts.json").read_text(encoding="utf-8"))


def write_state(tmp_path, state: dict) -> None:
    """Состояние дел на диск: cmd_check читает его из каталога состояния."""
    d = tmp_path / "sd"
    d.mkdir(parents=True, exist_ok=True)
    for name, record in state.items():
        (d / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


# --- реестр: граница данных ----------------------------------------------------------------------


def test_registry_loads_and_normalizes(tmp_path):
    path = write_registry(tmp_path, [duty("alpha", "7d", prod=True,
                                          expect={"rc": 0}, timeout_s=30)])
    entry = hw_duties.load_registry(path)["duties"][0]
    assert entry["name"] == "alpha" and entry["every_s"] == 7 * DAY
    assert entry["expect_rc"] == 0 and entry["prod"] is True and entry["timeout_s"] == 30.0


def test_registry_expect_receipt_only_means_no_rc_check(tmp_path):
    path = write_registry(tmp_path, [duty(expect={"receipt": "r.txt"})])
    entry = hw_duties.load_registry(path)["duties"][0]
    assert entry["expect_rc"] is None and entry["expect_receipt"] == "r.txt"


def test_registry_default_expect_is_rc0(tmp_path):
    entry = hw_duties.load_registry(write_registry(tmp_path, [duty()]))["duties"][0]
    assert entry["expect_rc"] == 0 and entry["expect_receipt"] is None


@pytest.mark.parametrize("duties_doc,frag", [
    ([duty(name="bad name!")], "name"),
    ([duty("x"), duty("x")], "дублирующиеся"),
    ([duty(every="7x")], "every"),
    ([duty(every="30m")], "коридора"),
    ([duty(command="true")], "command"),
    ([duty(command=[])], "command"),
    ([duty(unknown_key=1)], "неизвестные ключи"),
    ([duty(expect={"rc": "0"})], "expect.rc"),
    ([duty(limit={"path": "p"})], "max_bytes"),
    ([duty(limit={"path": "p", "max_bytes": 0})], "max_bytes"),
    ([duty(limit={"path": "p", "max_files": True})], "max_files"),
    ([duty(limit={"path": "p", "max_files": "2"})], "max_files"),
    ([duty(limit={"path": "p", "max_files": None})], "max_files"),  # пустое значение
    ([duty(limit={"path": "p", "bogus": 1})], "limit: неизвестные ключи"),
    ([duty(limit={"path": "p", "max_bytes": 8}, consumer="ghost")], "не найден в реестре"),
    ([duty(limit={"path": "p", "max_bytes": 8})], "без потребителя"),
    ([duty(prod="yes")], "prod"),
])
def test_registry_refusals(tmp_path, duties_doc, frag):
    path = write_registry(tmp_path, duties_doc)
    with pytest.raises(hw_duties.DutiesError, match=frag):
        hw_duties.load_registry(path)


def test_registry_requires_sink(tmp_path):
    path = write_registry(tmp_path, [duty()], sink={})
    with pytest.raises(hw_duties.DutiesError, match="sink"):
        hw_duties.load_registry(path)


def test_registry_missing_file(tmp_path):
    with pytest.raises(hw_duties.DutiesError, match="не читается"):
        hw_duties.load_registry(tmp_path / "absent.yaml")


def test_parse_every_units():
    assert hw_duties.parse_every("1d") == DAY
    assert hw_duties.parse_every("2h") == 2 * HOUR
    with pytest.raises(hw_duties.DutiesError):
        hw_duties.parse_every("7")
    with pytest.raises(hw_duties.DutiesError):
        hw_duties.parse_every(None)


# --- ночное окно ---------------------------------------------------------------------------------


def test_night_window_boundaries():
    assert hw_duties.in_night_window(ts(2026, 12, 1, 22, 0)) is True
    assert hw_duties.in_night_window(ts(2026, 12, 1, 21, 59)) is False
    assert hw_duties.in_night_window(ts(2026, 12, 2, 3, 0)) is True
    assert hw_duties.in_night_window(ts(2026, 12, 2, 6, 59)) is True
    assert hw_duties.in_night_window(ts(2026, 12, 2, 7, 0)) is False


# --- due -----------------------------------------------------------------------------------------


def test_due_never_run_is_due(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    assert [d["name"] for d in hw_duties.due(reg, {}, NOON)] == ["alpha"]


def test_due_recent_success_is_not_due(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty(every="7d")]))
    assert hw_duties.due(reg, st(last_success=NOON - 3 * DAY), NOON) == []


def test_due_old_success_is_due(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty(every="7d")]))
    state = st(last_success=NOON - 8 * DAY)
    assert [d["name"] for d in hw_duties.due(reg, state, NOON)] == ["alpha"]


def test_due_failed_duty_retries(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty(every="7d")]))
    state = failing_state(last_success=NOON - 8 * DAY)
    assert [d["name"] for d in hw_duties.due(reg, state, NOON)] == ["alpha"]


# --- тревоги сторожа -----------------------------------------------------------------------------


def test_check_overdue(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty(every="1d")]))
    state = st(last_success=NOON - 3 * DAY)
    alerts = hw_duties.check(reg, state, NOON)
    assert len(alerts) == 1 and alerts[0]["kind"] == "overdue"
    assert "48" in alerts[0]["detail"]  # порог every + запас = 48 ч, успеха нет 72 ч


def test_check_never_run_is_overdue(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    alerts = hw_duties.check(reg, {}, NOON)
    assert alerts[0]["kind"] == "overdue" and "ни разу" in alerts[0]["detail"]


def test_check_all_clear_no_alerts(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [
        duty("alpha"), duty("beta", every="30d", consumer="alpha")]))
    state = st()
    state.update(st("beta", last_success=NOON - 5 * DAY))
    assert hw_duties.check(reg, state, NOON) == []


def test_check_failed_rc(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    alerts = hw_duties.check(reg, failing_state(), NOON)
    assert [a["kind"] for a in alerts] == ["failed"]
    assert "код 2" in alerts[0]["detail"]


def test_check_failed_only_not_overdue_yet(tmp_path):
    """Успех 47 ч назад при пороге 48 ч: упало — тревога одна, без просрочки."""
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    assert [a["kind"] for a in hw_duties.check(reg, failing_state(), NOON)] == ["failed"]
    state = failing_state(last_success=NOON - 49 * HOUR)
    assert sorted(a["kind"] for a in hw_duties.check(reg, state, NOON)) == ["failed", "overdue"]


def test_check_failed_timeout(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    state = failing_state(last_timeout=True, last_miss="таймаут после 900 с")
    alerts = hw_duties.check(reg, state, NOON)
    assert [a["kind"] for a in alerts] == ["failed"]
    assert "таймаут" in alerts[0]["detail"]


def test_check_over_limit(tmp_path):
    big = tmp_path / "acc.log"
    big.write_text("x" * 128, encoding="utf-8")
    reg = hw_duties.load_registry(
        write_registry(tmp_path, [duty(consumer="beta"),
                                  duty("beta", consumer="alpha",
                                       limit={"path": str(big), "max_bytes": 64})]))
    fresh = st("alpha")  # дела в порядке: тревога только о накопителе
    fresh.update(st("beta"))
    alerts = hw_duties.check(reg, fresh, NOON)
    assert [a["kind"] for a in alerts] == ["over_limit"]
    assert "128 Б" in alerts[0]["detail"]
    big.write_text("x" * 64, encoding="utf-8")
    assert hw_duties.check(reg, fresh, NOON) == []


def test_check_over_limit_missing_file_is_no_alert(tmp_path):
    reg = hw_duties.load_registry(
        write_registry(tmp_path, [duty(consumer="beta"),
                                  duty("beta", consumer="alpha",
                                       limit={"path": str(tmp_path / "absent"),
                                             "max_bytes": 64})]))
    fresh = st("alpha")
    fresh.update(st("beta"))
    assert hw_duties.check(reg, fresh, NOON) == []


# --- накопители: limit и потребитель ------------------------------------------------------------


def test_registry_limit_without_consumer_refused(tmp_path):
    path = write_registry(tmp_path, [duty(limit={"path": "acc.log", "max_bytes": 64})])
    with pytest.raises(hw_duties.DutiesError, match="alpha"):
        hw_duties.load_registry(path)  # отказ называет дело


def test_registry_consumer_without_limit_ok(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty(), duty("beta", consumer="alpha")]))
    assert reg["duties"][1]["consumer"] == "alpha"


def test_registry_self_consumer_refused(tmp_path):
    # дело не может быть потребителем своего накопителя: иначе проверка пуста (ревью #633)
    path = write_registry(tmp_path, [duty(consumer="alpha",
                                          limit={"path": "acc.log", "max_bytes": 64})])
    with pytest.raises(hw_duties.DutiesError, match="само дело"):
        hw_duties.load_registry(path)


def test_registry_other_consumer_with_limit_ok(tmp_path):
    path = write_registry(tmp_path, [duty(consumer="beta",
                                          limit={"path": "acc.log", "max_bytes": 64}),
                                     duty("beta")])
    entry = hw_duties.load_registry(path)["duties"][0]
    assert entry["consumer"] == "beta" and entry["limit"]["path"] == "acc.log"


def test_registry_unknown_consumer_refused(tmp_path):
    path = write_registry(tmp_path, [duty(consumer="nobody")])
    with pytest.raises(hw_duties.DutiesError, match="nobody"):
        hw_duties.load_registry(path)


def test_real_registry_loads():
    reg = hw_duties.load_registry()  # DEFAULT_REGISTRY — настоящий config репозитория
    names = [d["name"] for d in reg["duties"]]
    assert names[0] == "duties-check" and len(names) == len(set(names))
    for d in reg["duties"]:  # у каждого накопителя — другой, существующий потребитель
        if d["limit"]:
            assert d["consumer"] in names and d["consumer"] != d["name"]


def test_registry_has_context_pack_refresh():
    """Дело #200: суточный refresh-all с таймаутом под часовые вызовы gbrain."""
    duty = next(d for d in hw_duties.load_registry()["duties"]
                if d["name"] == "context-pack-refresh")
    assert duty["every_s"] == 86400
    assert duty["command"] == ["python3", "tools/memory/context_pack.py",
                               "refresh-all"]
    assert duty["expect_rc"] == 0 and duty["prod"] is False
    assert duty["timeout_s"] == 1800
    assert duty["limit"] is None  # пакеты перезаписываются, накопителя нет


def test_real_registry_accumulators_and_observation_archive():
    """Живой реестр (#193/#194): накопители журнал/долг с потребителями, дело разбора."""
    reg = hw_duties.load_registry()
    accs = {a["name"]: a for a in reg["accumulators"]}
    assert {"observation-log", "notes-debt"} <= set(accs)
    assert accs["observation-log"]["consumer"] == "observation-archive"
    assert accs["observation-log"]["limit"] == {"max_files": 60}
    assert accs["notes-debt"]["consumer"] == "notes-pass"
    assert accs["notes-debt"]["limit"] == {"max_open": 40}
    duty = next(d for d in reg["duties"] if d["name"] == "observation-archive")
    assert duty["every_s"] == 2_592_000  # every 30d
    assert duty["command"] == ["python3", "tools/memory/obsarchive.py", "review"]
    assert duty["expect_rc"] == 0 and duty["prod"] is False and duty["timeout_s"] == 600.0


def test_check_consumer_missing_survives_for_state(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty(), duty("beta", consumer="alpha")]))
    reg["duties"][1]["consumer"] = "nobody"  # правка мимо загрузчика: проверка в check остаётся
    fresh = st()  # оба дела свежие: тревога только о потребителе
    fresh.update(st("beta"))
    alerts = hw_duties.check(reg, fresh, NOON)
    assert [a["kind"] for a in alerts] == ["consumer_missing"]
    assert "nobody" in alerts[0]["detail"]


def test_check_max_files_counts_top_level_md_only(tmp_path):
    acc = tmp_path / "journal"
    acc.mkdir()
    for name in ("a.md", "b.md", "c.md", "note.txt"):
        (acc / name).write_text("x" * 10, encoding="utf-8")
    (acc / "archive").mkdir()
    (acc / "archive" / "old.md").write_text("x" * 1000, encoding="utf-8")
    reg = hw_duties.load_registry(write_registry(
        tmp_path, [duty("beta"), duty(consumer="beta", limit={"path": str(acc), "max_files": 2})]))
    alerts = hw_duties.check(reg, {**st("alpha"), **st("beta")}, NOON)
    assert [a["kind"] for a in alerts] == ["over_limit"]
    assert "файлов 3 > 2" in alerts[0]["detail"]  # подкаталог archive/ не считался


def test_check_dir_size_ignores_subdirs(tmp_path):
    acc = tmp_path / "acc"
    acc.mkdir()
    (acc / "a.md").write_text("x" * 64, encoding="utf-8")
    (acc / "sub").mkdir()
    (acc / "sub" / "big.md").write_text("x" * 4096, encoding="utf-8")
    reg = hw_duties.load_registry(write_registry(
        tmp_path, [duty("beta"), duty(consumer="beta", limit={"path": str(acc), "max_bytes": 128})]))
    assert hw_duties.check(reg, {**st("alpha"), **st("beta")}, NOON) == []


def test_check_limit_tilde_path_expanded(tmp_path, monkeypatch):
    home = tmp_path / "home"
    acc = home / "obs"
    acc.mkdir(parents=True)
    for i in range(3):
        (acc / f"f{i}.md").write_text("x", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    reg = hw_duties.load_registry(write_registry(
        tmp_path, [duty("beta"), duty(consumer="beta", limit={"path": "~/obs", "max_files": 2})]))
    alerts = hw_duties.check(reg, {**st("alpha"), **st("beta")}, NOON)
    assert [a["kind"] for a in alerts] == ["over_limit"]
    assert "~/obs" in alerts[0]["detail"]  # в сообщении путь как в реестре


# --- накопители реестра: верхний ключ accumulators (#193/#194) -----------------------------------


def acc(name="observation-log", **over):
    entry = {"name": name, "path": "~/obs/log", "limit": {"max_files": 60},
             "consumer": "reader"}
    entry.update(over)
    return entry


def test_accumulator_without_consumer_refused_names_it(tmp_path):
    """Критерий #193: накопитель без потребителя — ошибка, текст называет накопитель."""
    path = write_registry(tmp_path, [duty("reader")],
                          accumulators=[{"name": "loose-journal", "path": "~/obs",
                                         "limit": {"max_files": 60}}])
    with pytest.raises(hw_duties.DutiesError, match="loose-journal"):
        hw_duties.load_registry(path)


def test_accumulator_with_consumer_loads(tmp_path):
    path = write_registry(tmp_path, [duty("reader")], accumulators=[acc()])
    entry = hw_duties.load_registry(path)["accumulators"][0]
    assert entry["name"] == "observation-log" and entry["consumer"] == "reader"
    assert entry["path"] == "~/obs/log" and entry["limit"] == {"max_files": 60}


@pytest.mark.parametrize("accumulators,frag", [
    ([acc(consumer="ghost")], "ghost"),                      # потребитель не из дел
    ([acc(limit=None)], "limit"),                            # без предела
    ([acc(limit={"max_open": 40})], "max_open"),             # max_open — не для path
    ([acc(limit={"max_files": 60, "bogus": 1})], "неизвестные ключи"),
    ([acc(unknown_key=1)], "неизвестные ключи"),
    ([{"name": "notes-debt", "where": "задачи GitHub", "path": "~/obs",
       "limit": {"max_open": 40}, "consumer": "reader"}], "ровно один"),
    ([{"name": "notes-debt", "limit": {"max_open": 40}, "consumer": "reader"}], "ровно один"),
    ([{"name": "notes-debt", "where": "задачи GitHub",
       "limit": {"max_bytes": 8}, "consumer": "reader"}], "max_bytes"),
    ([{"name": "notes-debt", "where": "задачи GitHub",
       "limit": {}, "consumer": "reader"}], "max_open"),
    ([acc(limit={"max_files": None})], "max_files"),         # пустое `max_files:` (ревью #645)
    ([{"name": "notes-debt", "where": "задачи GitHub",
       "limit": {"max_open": None}, "consumer": "reader"}], "max_open"),  # пустое `max_open:`
    ([acc(name="reader")], "совпадают"),                     # имя занято делом
    ([acc(), acc()], "дублирующиеся"),
    ([acc(name="bad name!")], "name"),
])
def test_accumulator_refusals(tmp_path, accumulators, frag):
    path = write_registry(tmp_path, [duty("reader")], accumulators=accumulators)
    with pytest.raises(hw_duties.DutiesError, match=frag):
        hw_duties.load_registry(path)


def test_check_accumulator_over_limit_names_it(tmp_path):
    """61 *.md при max_files 60 — тревога over_limit с именем накопителя; 60 — нет."""
    journal_dir = tmp_path / "journal"
    journal_dir.mkdir()
    for i in range(61):
        (journal_dir / f"n{i:02d}.md").write_text("x", encoding="utf-8")
    path = write_registry(tmp_path, [duty("reader")], accumulators=[
        {"name": "observation-log", "path": str(journal_dir),
         "limit": {"max_files": 60}, "consumer": "reader"}])
    reg = hw_duties.load_registry(path)
    alerts = hw_duties.check(reg, st("reader"), NOON)
    assert [a["kind"] for a in alerts] == ["over_limit"]
    assert alerts[0]["duty"] == "observation-log"
    assert "файлов 61 > 60" in alerts[0]["detail"]
    assert "[observation-log] over_limit" in hw_duties.format_message(alerts)
    (journal_dir / "n00.md").unlink()
    assert hw_duties.check(reg, st("reader"), NOON) == []


def test_check_where_accumulator_is_not_measured(tmp_path):
    """where-накопитель (сети в check нет) сторожем не мерится: тревог нет."""
    path = write_registry(tmp_path, [duty("reader")], accumulators=[
        {"name": "notes-debt", "where": "задачи GitHub с меткой review-notes-debt",
         "limit": {"max_open": 40}, "consumer": "reader"}])
    reg = hw_duties.load_registry(path)
    assert hw_duties.check(reg, st("reader"), NOON) == []


# --- выполнение созревших дел --------------------------------------------------------------------


def test_run_due_records_success_and_skips_fresh(tmp_path):
    reg = hw_duties.load_registry(
        write_registry(tmp_path, [duty("fresh"), duty("stale", every="7d")]))
    state = st("fresh")  # fresh — только что успешно; stale — никогда
    calls = []

    def runner(command, timeout_s):
        calls.append((tuple(command), timeout_s))
        return {"rc": 0}

    out = hw_duties.run_due(reg, state, NOON, state_dir=tmp_path / "sd", runner=runner)
    assert calls == [(("true",), 900.0)] and out["total"] == 2
    assert [e["name"] for e in out["ran"]] == ["stale"] and out["ran"][0]["ok"] is True
    assert out["skipped"] == ["fresh"]
    saved = json.loads((tmp_path / "sd" / "stale.json").read_text(encoding="utf-8"))
    assert saved["last_ok"] is True and saved["last_success"] == NOON
    assert (tmp_path / "sd" / "fresh.json").exists() is False


def test_run_rc_nonzero_is_failed(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    out = hw_duties.run_due(reg, {}, NOON, state_dir=tmp_path / "sd",
                            runner=lambda command, timeout_s: {"rc": 3})
    record = json.loads((tmp_path / "sd" / "alpha.json").read_text(encoding="utf-8"))
    assert out["ran"][0]["ok"] is False and record["last_ok"] is False
    assert record["last_rc"] == 3 and record["last_success"] is None
    alerts = hw_duties.check(reg, hw_duties.load_state(tmp_path / "sd"), NOON)
    assert [a["kind"] for a in alerts] == ["failed"] and "код 3" in alerts[0]["detail"]


def test_run_timeout_is_failed(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    out = hw_duties.run_due(reg, {}, NOON, state_dir=tmp_path / "sd",
                            runner=lambda command, timeout_s: {"rc": None, "timeout": True})
    record = json.loads((tmp_path / "sd" / "alpha.json").read_text(encoding="utf-8"))
    assert out["ran"][0]["timeout"] is True and record["last_timeout"] is True
    alerts = hw_duties.check(reg, hw_duties.load_state(tmp_path / "sd"), NOON)
    assert [a["kind"] for a in alerts] == ["failed"] and "таймаут" in alerts[0]["detail"]


def test_run_timeout_kills_real_process(tmp_path):
    reg = hw_duties.load_registry(
        write_registry(tmp_path, [duty(command=["sleep", "30"], timeout_s=1)]))
    out = hw_duties.run_due(reg, {}, NOON, state_dir=tmp_path / "sd")
    assert out["ran"][0]["timeout"] is True and out["ran"][0]["ok"] is False


def test_run_missing_program_is_failed_not_crash(tmp_path):
    reg = hw_duties.load_registry(
        write_registry(tmp_path, [duty(command=["definitely-absent-binary-xyz"])]))
    out = hw_duties.run_due(reg, {}, NOON, state_dir=tmp_path / "sd")
    assert out["ran"][0]["ok"] is False
    record = json.loads((tmp_path / "sd" / "alpha.json").read_text(encoding="utf-8"))
    assert record["last_rc"] is None and "не состоялся" in record["last_miss"]


def test_run_receipt(tmp_path):
    receipt = tmp_path / "r.txt"
    receipt.write_text("done", encoding="utf-8")
    reg = hw_duties.load_registry(
        write_registry(tmp_path, [duty(expect={"receipt": str(receipt)})]))
    hw_duties.run_due(reg, {}, NOON, state_dir=tmp_path / "sd",
                      runner=lambda command, timeout_s: {"rc": 7})  # код игнорируется
    record = json.loads((tmp_path / "sd" / "alpha.json").read_text(encoding="utf-8"))
    assert record["last_ok"] is True
    assert record["last_receipt_hash"] == hashlib.sha256(b"done").hexdigest()
    receipt.unlink()
    hw_duties.run_due(reg, {}, NOON + 2 * DAY, state_dir=tmp_path / "sd",
                      runner=lambda command, timeout_s: {"rc": 0})
    record = json.loads((tmp_path / "sd" / "alpha.json").read_text(encoding="utf-8"))
    assert record["last_ok"] is False and "нет квитанции" in record["last_miss"]
    # прежний хеш сохранён: последнее состояние квитанции не потеряно
    assert record["last_receipt_hash"] == hashlib.sha256(b"done").hexdigest()


def test_relative_receipt_resolved_from_repo_root(tmp_path):
    """Относительный путь квитанции — от корня чекаута (cwd дела), не от cwd процесса
    hw-run: сторож находит квитанцию из любого каталога вызова."""
    (tmp_path / "repo-root" / "var").mkdir(parents=True, exist_ok=True)
    (tmp_path / "repo-root" / "var" / "r.txt").write_text("done", encoding="utf-8")
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty(expect={"receipt": "var/r.txt"})]))
    out = hw_duties.run_due(reg, {}, NOON, state_dir=tmp_path / "sd",
                            runner=lambda command, timeout_s: {"rc": 0})
    assert out["ran"][0]["ok"] is True


def test_relative_limit_path_resolved_from_repo_root(tmp_path):
    (tmp_path / "repo-root" / "var").mkdir(parents=True, exist_ok=True)
    big = tmp_path / "repo-root" / "var" / "acc.log"
    big.write_text("x" * 128, encoding="utf-8")
    reg = hw_duties.load_registry(
        write_registry(tmp_path, [duty(limit={"path": "var/acc.log", "max_bytes": 64},
                                       consumer="beta"), duty("beta")]))
    alerts = hw_duties.check(reg, {**st("alpha"), **st("beta")}, NOON)
    assert [a["kind"] for a in alerts] == ["over_limit"]
    assert "размер 128 Б" in alerts[0]["detail"]  # относительный путь прочитан от корня чекаута


def test_check_tolerates_wrong_typed_state(tmp_path):
    """Битые типы в файле состояния (не число в last_success) — как отсутствующие,
    не краш: дело числится упавшим и созревшим для повторного запуска."""
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    state = {"alpha": {"last_success": "вчера", "last_started": NOON - HOUR,
                       "last_ok": False, "last_rc": 2}}
    alerts = hw_duties.check(reg, state, NOON)
    assert [a["kind"] for a in alerts] == ["failed"]
    assert [d["name"] for d in hw_duties.due(reg, state, NOON)] == ["alpha"]


def test_run_state_survives_concurrent_writer(tmp_path):
    """Параллельная запись того же дела: обе записи в файле, никто не затёрт."""
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    hw_duties.run_due(reg, {}, NOON, state_dir=tmp_path / "sd",
                      runner=lambda command, timeout_s: {"rc": 0})
    hw_duties._save_duty_state(tmp_path / "sd", "alpha", {"last_miss": "параллельная правка"})
    record = json.loads((tmp_path / "sd" / "alpha.json").read_text(encoding="utf-8"))
    assert record["last_miss"] == "параллельная правка" and record["last_ok"] is True


# --- сток: окно, прод, повторы -------------------------------------------------------------------


def test_morning_new_alert_sent_once(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    write_state(tmp_path, failing_state())
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink_script(tmp_path), now=NOON)
    lines = sink_lines(tmp_path)
    assert len(lines) == 1 and "[alpha] failed" in lines[0]
    assert alerts_state(tmp_path)["pending"] == {}
    assert "alpha:failed" in alerts_state(tmp_path)["sent"]


def test_night_window_holds_until_morning_one_message(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    write_state(tmp_path, failing_state())
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink_script(tmp_path), now=NIGHT)
    assert sink_lines(tmp_path) == []  # ночью не-прод тревога молчит
    state = alerts_state(tmp_path)
    assert "alpha:failed" in state["pending"] and state["sent"] == {}
    # утром — ровно одно сообщение, отложенное ушло и помечено отправленным
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink_script(tmp_path), now=MORNING)
    lines = sink_lines(tmp_path)
    assert len(lines) == 1 and "[alpha] failed" in lines[0]
    state = alerts_state(tmp_path)
    assert state["pending"] == {} and "alpha:failed" in state["sent"]


def test_prod_alert_sent_immediately_at_night(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty(prod=True)]))
    write_state(tmp_path, failing_state())
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink_script(tmp_path), now=NIGHT)
    lines = sink_lines(tmp_path)
    assert len(lines) == 1 and "[alpha] failed" in lines[0]
    state = alerts_state(tmp_path)
    assert state["pending"] == {} and "alpha:failed" in state["sent"]


def test_repeat_of_sent_set_is_not_resent(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    write_state(tmp_path, failing_state())
    sink = sink_script(tmp_path)
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON)
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON + 1800)
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON + 3600)
    assert len(sink_lines(tmp_path)) == 1


def test_changed_set_sends_only_new_alerts(tmp_path):
    """Добавившееся дело — новый набор: второе сообщение несёт только новое."""
    sink = sink_script(tmp_path)
    reg_path = write_registry(tmp_path, [duty()])
    state_dir = tmp_path / "sd"
    reg = hw_duties.load_registry(reg_path)
    hw_duties.run_due(reg, failing_state(), NOON, state_dir=state_dir,
                      runner=lambda command, timeout_s: {"rc": 2})
    hw_duties.cmd_check(reg_path, state_dir, sink_cmd=sink, now=NOON)
    assert len(sink_lines(tmp_path)) == 1
    reg_path = write_registry(tmp_path, [duty(), duty("beta", consumer="alpha")])
    hw_duties.cmd_check(reg_path, state_dir, sink_cmd=sink, now=NOON + 1800)
    lines = sink_lines(tmp_path)
    assert len(lines) == 2 and "тревог 1" in lines[1] and "[beta]" in lines[1]


def test_sink_failure_retries_later(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    write_state(tmp_path, failing_state())
    bad = tmp_path / "bad.sh"
    bad.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    bad.chmod(0o755)
    with pytest.raises(hw_duties.DutiesError, match="сток не принял"):
        hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=str(bad), now=NOON)
    assert sink_lines(tmp_path) == []
    state = alerts_state(tmp_path)
    assert "alpha:failed" in state["pending"] and state["sent"] == {}
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink_script(tmp_path),
                        now=NOON + 1800)
    assert len(sink_lines(tmp_path)) == 1


def test_resolved_alert_stops_alerting(tmp_path):
    """Дело исправлено — тревога ушла из факта и не шлётся снова."""
    sink = sink_script(tmp_path)
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    hw_duties.run_due(reg, failing_state(), NOON, state_dir=tmp_path / "sd",
                      runner=lambda command, timeout_s: {"rc": 0})  # исправили
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON + HOUR)
    assert sink_lines(tmp_path) == []
    assert alerts_state(tmp_path)["sent"] == {}


def test_alert_after_fix_and_new_failure_is_sent_again(tmp_path):
    """Сбой → тревога; починка → факт пуст; новый сбой в ту же неделю → тревога снова доходит."""
    sink = sink_script(tmp_path)
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    write_state(tmp_path, failing_state())
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON)
    assert len(sink_lines(tmp_path)) == 1
    hw_duties.run_due(reg, failing_state(), NOON + HOUR, state_dir=tmp_path / "sd",
                      runner=lambda command, timeout_s: {"rc": 0})  # починили
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON + 2 * HOUR)
    assert "alpha:failed" not in alerts_state(tmp_path)["sent"]
    hw_duties.run_due(reg, {}, NOON + 2 * DAY, state_dir=tmp_path / "sd",
                      runner=lambda command, timeout_s: {"rc": 2})  # снова сломалось
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON + 2 * DAY + HOUR)
    lines = sink_lines(tmp_path)
    assert len(lines) == 2 and "[alpha] failed" in lines[1]


def test_sent_history_expires_after_week(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    write_state(tmp_path, failing_state())
    sink = sink_script(tmp_path)
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON)
    assert len(sink_lines(tmp_path)) == 1
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON + 8 * DAY)
    assert len(sink_lines(tmp_path)) == 2  # давняя отправка забылась: хроника снова тревожит


# --- сток по умолчанию: комментарий карточки не затирается ---------------------------------------


def default_sink_registry(tmp_path) -> dict:
    reg = hw_duties.load_registry(write_registry(
        tmp_path, [duty()], sink={"worktree": "name:fake-wt"}))
    write_state(tmp_path, failing_state())
    return reg


def test_default_sink_reads_card_and_puts_alert_on_top(tmp_path, monkeypatch):
    """Умолчательный сток не затирает комментарий карточки: сначала show, потом set;
    тревога сверху, прежний текст ниже."""
    install_orca(tmp_path, monkeypatch, comment="заметка владельца")
    reg = default_sink_registry(tmp_path)
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", now=NOON)
    calls = orca_calls(tmp_path)
    assert calls[0] == ["worktree", "show", "--worktree", "name:fake-wt", "--json"]
    assert calls[1][:4] == ["worktree", "set", "--worktree", "name:fake-wt"]
    comment = orca_set_comments(tmp_path)[0]
    assert comment.startswith("hw-run duties: тревог 1")
    assert comment.endswith("заметка владельца")
    assert "\n\nзаметка владельца" in comment
    state = alerts_state(tmp_path)
    assert state["pending"] == {} and "alpha:failed" in state["sent"]


def test_default_sink_empty_card_sends_alert_only(tmp_path, monkeypatch):
    install_orca(tmp_path, monkeypatch, comment="")
    reg = default_sink_registry(tmp_path)
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", now=NOON)
    comment = orca_set_comments(tmp_path)[0]
    assert comment.startswith("hw-run duties: тревог 1")
    assert "\n\n" not in comment


def test_default_sink_truncates_old_tail_and_keeps_alert(tmp_path, monkeypatch):
    """Предел CARD_COMMENT_MAX: хвост прежнего текста обрезается с «…», тревога целиком."""
    install_orca(tmp_path, monkeypatch, comment="старая строка " * 1000)
    reg = default_sink_registry(tmp_path)
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", now=NOON)
    comment = orca_set_comments(tmp_path)[0]
    assert len(comment) <= hw_duties.CARD_COMMENT_MAX
    assert comment.startswith("hw-run duties: тревог 1")
    assert comment.endswith("…")
    assert "старая строка" in comment


# --- круг 5 (ревью #809): карточка не теряет тревоги сторожа ----------------------------------------


def _sized(prefix: str, total: int) -> str:
    """Строка заданной длины: префикс + заполнитель."""
    assert len(prefix) <= total
    return prefix + "!" * (total - len(prefix))


def _card_sink(monkeypatch):
    """Подменные чтение/запись карточки: show возвращает накопленный текст,
    set запоминает новый. Возвращает dict с полем text."""
    card = {"text": ""}

    def fake_read(selector, timeout_s=hw_duties.SINK_TIMEOUT_S):
        return card["text"], ""

    def fake_send(argv, timeout_s=hw_duties.SINK_TIMEOUT_S):
        card["text"] = argv[argv.index("--comment") + 1]
        return True

    monkeypatch.setattr(hw_duties, "_read_card_comment", fake_read)
    monkeypatch.setattr(hw_duties, "_send", fake_send)
    return card


def test_night_lines_do_not_eat_alert_package(tmp_path, monkeypatch):
    """Круг 5 (Codex, блокирующая): карточка не теряет тревоги сторожа.
    Пакет тревог 3704 знака, затем две ночные строки по 330 — тревога целиком
    в карточке после обеих записей: при слиянии режется только старый текст
    под новым, новый текст целиком."""
    card = _card_sink(monkeypatch)
    registry = {"sink": {"worktree": "name:fake-wt"}}
    alert = _sized("hw-run duties: тревог 2: [alpha] failed: код 1", 3704)
    night1 = _sized("Ночь 2026-12-11: НЕ зелёное — shopware: провален: failure", 330)
    night2 = _sized("Ночь 2026-12-11: НЕ зелёное — ci-night-shift: провален", 330)
    assert len(alert) == 3704 and len(night1) == len(night2) == 330
    assert hw_duties.deliver_sink(registry, None, alert)
    assert hw_duties.deliver_sink(registry, None, night1)
    assert hw_duties.deliver_sink(registry, None, night2)
    comment = card["text"]
    assert alert in comment          # тревога целиком после обеих записей
    assert night1 in comment and night2 in comment


def test_overlong_new_message_clipped_with_visible_mark(tmp_path, monkeypatch):
    """Круг 5: новый текст сам длиннее лимита Orca — обрезается его хвост с
    пометкой «…обрезано» (не молча), длиной ровно в лимит."""
    card = _card_sink(monkeypatch)
    registry = {"sink": {"worktree": "name:fake-wt"}}
    message = _sized("hw-run duties: тревог 1: [alpha] failed: ",
                     hw_duties.CARD_COMMENT_MAX + 500)
    assert hw_duties.deliver_sink(registry, None, message)
    comment = card["text"]
    assert len(comment) == hw_duties.CARD_COMMENT_MAX
    assert comment.endswith("…обрезано")


def test_sink_lock_getpwuid_key_error_keeps_alert_pending(
        tmp_path, monkeypatch, capsys):
    """Круг 5: sink_lock_path() внутри try — KeyError (getpwuid без записи
    passwd) и OSError дают отказ захвата замка, а не исключение наружу:
    тревога остаётся в pending, alerts.json сохранён, check завершается
    DutiesError — существующая ветка отказа стока."""
    reg = default_sink_registry(tmp_path)

    def getpwuid_boom(uid):
        raise KeyError(f"getpwuid(): uid not found: {uid}")

    monkeypatch.setattr(hw_duties.pwd, "getpwuid", getpwuid_boom)
    # настоящий sink_lock_path: домашний каталог из passwd (не из tmp-фичи)
    monkeypatch.setattr(
        hw_duties, "sink_lock_path",
        lambda: Path(hw_duties.pwd.getpwuid(os.getuid()).pw_dir)
        / ".local" / "state" / "hw-run" / "duties" / "sink.lock")
    with pytest.raises(hw_duties.DutiesError, match="сток не принял"):
        hw_duties.cmd_check(reg["path"], tmp_path / "sd", now=NOON)
    state = alerts_state(tmp_path)
    assert "alpha:failed" in state["pending"] and state["sent"] == {}
    err = capsys.readouterr().err
    assert "замок стока не открыт: KeyError" in err


@pytest.mark.parametrize("show_rc, show_out", [(1, None), (0, "не json"),
                                               (0, json.dumps({"result": {}}))])
def test_default_sink_unreadable_card_keeps_alert_pending(
        tmp_path, monkeypatch, capsys, show_rc, show_out):
    """Карточка не читается (код, не JSON, нет поля) — тревога НЕ отправляется:
    затирание чужого текста хуже задержки. set не вызывается, тревога в pending."""
    install_orca(tmp_path, monkeypatch, show_rc=show_rc, show_out=show_out)
    reg = default_sink_registry(tmp_path)
    with pytest.raises(hw_duties.DutiesError, match="сток не принял"):
        hw_duties.cmd_check(reg["path"], tmp_path / "sd", now=NOON)
    assert orca_set_comments(tmp_path) == []
    assert orca_calls(tmp_path)[0][1] == "show"  # show был, set — нет
    state = alerts_state(tmp_path)
    assert "alpha:failed" in state["pending"] and state["sent"] == {}
    err = capsys.readouterr().err
    assert "не прочитан" in err and err.count("сток:") == 1  # одна строка с причиной


# --- замок стока: два писателя не затирают друг друга -----------------------------------------------


def test_two_writers_serialize_on_sink_lock(tmp_path):
    """Два процесса пишут в карточку через подменной orca с медленным show:
    show → merge → set сериализуются одним замком sink.lock — в итоговом
    тексте обе строки и прежний текст (без замка медленный show давал бы
    обоим старый комментарий, и второй затёр бы первого)."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    state = tmp_path / "card.txt"
    state.write_text("прежний текст", encoding="utf-8")
    lock = tmp_path / "duties" / "sink.lock"
    script = bin_dir / "orca"
    script.write_text("\n".join([
        "#!/usr/bin/env python3",
        "import json, sys, time",
        "if sys.argv[1:3] == ['worktree', 'show']:",
        "    time.sleep(0.4)  # медленный show: обе руки успевают прочитать старое",
        f"    comment = open({str(state)!r}, encoding='utf-8').read()",
        "    print(json.dumps({'result': {'worktree': {'comment': comment}}}))",
        "    sys.exit(0)",
        "if sys.argv[1:3] == ['worktree', 'set']:",
        "    i = sys.argv.index('--comment')",
        f"    open({str(state)!r}, 'w', encoding='utf-8').write(sys.argv[i + 1])",
        "    sys.exit(0)",
        "sys.exit(0)",
    ]) + "\n", encoding="utf-8")
    script.chmod(0o755)
    tools = str(Path(hw_duties.__file__).parent)
    child = textwrap.dedent(f"""
        import sys
        from pathlib import Path
        sys.path.insert(0, {tools!r})
        import hw_duties
        hw_duties.sink_lock_path = lambda: Path({str(lock)!r})
        registry = {{"sink": {{"worktree": "name:fake-wt"}}}}
        sys.exit(0 if hw_duties.deliver_sink(registry, None, sys.argv[1]) else 1)
    """)
    env = dict(os.environ,
               PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    procs = [subprocess.Popen([sys.executable, "-c", child, message],
                              env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
             for message in ("строка один", "строка два")]
    for proc in procs:
        _out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
    text = state.read_text(encoding="utf-8")
    assert "строка один" in text
    assert "строка два" in text
    assert "прежний текст" in text


def test_sink_lock_wait_is_bounded_and_refuses(tmp_path, monkeypatch, capsys):
    """Замок стока занят — ожидание ограничено (SINK_LOCK_TIMEOUT_S), не
    дождался — отказ доставки, сток не зовётся."""
    monkeypatch.setattr(hw_duties, "SINK_LOCK_TIMEOUT_S", 0.2)
    lock = tmp_path / "duties" / "sink.lock"
    lock.parent.mkdir(parents=True)
    held = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        registry = {"sink": {"worktree": "name:fake-wt"}}
        assert hw_duties.deliver_sink(registry, None, "тревога") is False
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        os.close(held)
    assert "замок" in capsys.readouterr().err


class _FakeTime:
    """Детерминированные часы: sleep продвигает время, реального ожидания нет."""

    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def test_sink_lock_wait_does_not_overshoot_deadline(tmp_path, monkeypatch):
    """Круг 3 (п.4, ревью job-20261229T182739-28a846): сон в ожидании замка не
    длиннее остатка срока, после сна срок сверяется заново — отказ не позже
    wait_s (старый код спал полные 50 мс поверх срока: 0.15 > 0.12).
    Круг 4 (ревью job-20261229T190024-40428f, п.3): в замок передаётся абсолютный
    срок (time.monotonic), а не wait_s."""
    fake = _FakeTime()
    monkeypatch.setattr(hw_duties, "time", fake)
    lock = tmp_path / "duties" / "sink.lock"
    lock.parent.mkdir(parents=True)
    held = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        deadline = fake.now + 0.12
        fd, reason = hw_duties._acquire_sink_lock(deadline)
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        os.close(held)
    assert fd is None and "не освобождён" in reason
    assert fake.now <= deadline             # рубеж срока не перейдён
    assert all(s <= 0.05 for s in fake.slept)    # сон укорочен до остатка


def test_sink_lock_fstat_failure_closes_fd_and_refuses(tmp_path, monkeypatch):
    """Круг 4 (ревью job-20261229T190024-40428f, п.3): fstat по открытому fd
    замка отказал — fd закрывается и возвращается нормальный отказ замка
    (None, причина), без исключения наружу и без утечки дескриптора.
    Python 3.13 (public-ci, hollywool-agents-core, shard 3): os.fstat подменяем
    только для fd замка и восстанавливаем до проверок — сторонний fstat
    процесса (pytest/stdlib) не ловит наш отказ."""
    lock = tmp_path / "duties" / "sink.lock"
    lock.parent.mkdir(parents=True)
    seed = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)   # фиксируем inode замка
    os.close(seed)
    lock_stat = lock.stat()
    real_fstat = os.fstat
    seen = []

    def failing_fstat(fd):   # отказ только по fd замка, прочие fstat — как есть
        info = real_fstat(fd)
        if (info.st_dev, info.st_ino) == (lock_stat.st_dev, lock_stat.st_ino):
            seen.append(fd)
            raise OSError("fstat отказал")
        return info

    monkeypatch.setattr(os, "fstat", failing_fstat)
    try:
        fd, reason = hw_duties._acquire_sink_lock(time.monotonic() + 0.5)
    finally:
        # до любых проверок: os.fstat нужен самому процессу (pytest/stdlib),
        # нельзя держать глобальный отказ во время assert/pytest.raises
        monkeypatch.setattr(os, "fstat", real_fstat)
    assert fd is None and reason is not None
    assert "fstat" in reason
    assert seen, "fstat по fd замка не вызван"
    with pytest.raises(OSError):    # EBADF: fd закрыт, не утёк
        real_fstat(seen[0])


def test_sink_lock_slow_setup_does_not_extend_caller_deadline(
        tmp_path, monkeypatch):
    """Круг 4 (п.3): медленный setup (mkdir/open/fstat) съедает часть срока
    вызывающего — ожидание замка не продлевается за исходный рубеж: в замок
    уходит абсолютный срок вызывающего, а не свежий wait_s после open/fstat
    (старый код откладывал deadline на время setup: 1000.08 + 0.12 > 1000.12)."""
    fake = _FakeTime()
    monkeypatch.setattr(hw_duties, "time", fake)
    lock = tmp_path / "duties" / "sink.lock"
    lock.parent.mkdir(parents=True)
    real_fstat = os.fstat

    def slow_fstat(fd):
        fake.now += 0.08          # setup «съедает» часть срока вызывающего
        return real_fstat(fd)

    monkeypatch.setattr(os, "fstat", slow_fstat)
    held = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        deadline = fake.now + 0.12
        fd, reason = hw_duties._acquire_sink_lock(deadline)
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        os.close(held)
    assert fd is None and "не освобождён" in reason
    assert fake.now <= deadline    # исходный рубеж срока не перейдён


def test_sink_lock_refuses_fifo_without_blocking(tmp_path):
    """Круг 3 (п.4): FIFO под именем sink.lock — открытие не блокируется
    (O_NONBLOCK), файл не обычный — отказ замка без ожидания."""
    lock = tmp_path / "duties" / "sink.lock"
    lock.parent.mkdir(parents=True)
    os.mkfifo(lock)
    box = {}

    def call():
        box["result"] = hw_duties._acquire_sink_lock(time.monotonic() + 0.5)

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive(), "открытие замка заблокировалось на FIFO"
    fd, reason = box["result"]
    assert fd is None and "не обычный файл" in reason


def test_sink_lock_refuses_symlink(tmp_path):
    """Круг 3 (п.4): симлинк под именем sink.lock — открытие без следования
    (O_NOFOLLOW), отказ замка; чужой файл-цель не читается и не трогается."""
    victim = tmp_path / "victim.lock"
    victim.write_text("чужой замок\n", encoding="utf-8")
    lock = tmp_path / "duties" / "sink.lock"
    lock.parent.mkdir(parents=True)
    lock.symlink_to(victim)
    fd, reason = hw_duties._acquire_sink_lock(time.monotonic() + 0.5)
    assert fd is None and reason is not None
    assert "не открыт" in reason            # ELOOP пойман как отказ открытия
    assert victim.read_text(encoding="utf-8") == "чужой замок\n"
    assert lock.is_symlink()


# --- круг 3 (ревью #809): доставка под абсолютным сроком программы ----------------------------------


def _record_delivery(monkeypatch, tmp_path, *, show_sleep_s=0.0) -> dict:
    """Подменить замок, show и set на записывающие заглушки: вернуть словарь
    наблюдений (wait замка, таймауты show и set)."""
    recorded = {}
    fd = os.open(tmp_path / "lock-fd.txt", os.O_WRONLY | os.O_CREAT, 0o600)

    def fake_lock(lock_deadline):
        recorded["lock_deadline"] = lock_deadline
        return fd, None

    def fake_read(selector, timeout_s=None):
        recorded.setdefault("show", []).append(timeout_s)
        if show_sleep_s:
            time.sleep(show_sleep_s)   # show «занимает» время доставки
        return "старый текст", ""

    def fake_send(argv, timeout_s=None):
        recorded.setdefault("set", []).append(timeout_s)
        return True

    monkeypatch.setattr(hw_duties, "_acquire_sink_lock", fake_lock)
    monkeypatch.setattr(hw_duties, "_read_card_comment", fake_read)
    monkeypatch.setattr(hw_duties, "_send", fake_send)
    return recorded


def test_deliver_sink_deadline_recomputes_each_step(tmp_path, monkeypatch):
    """Пункт 9: deadline — абсолютный срок программы (time.monotonic): перед
    ожиданием замка, show и set остаток пересчитывается до него — show
    «занял» 0.2 с, таймаут set меньше таймаута show, ни один шаг не длиннее
    остатка."""
    recorded = _record_delivery(monkeypatch, tmp_path, show_sleep_s=0.2)
    registry = {"sink": {"worktree": "name:fake-wt"}}
    deadline = time.monotonic() + 5.0
    assert hw_duties.deliver_sink(registry, None, "строка", deadline=deadline)
    # в замок уходит сам срок вызывающего (ограниченный SINK_LOCK_TIMEOUT_S),
    # а не остаток на момент вызова (круг 4, ревью job-20261229T190024-40428f, п.3)
    assert recorded["lock_deadline"] == pytest.approx(deadline)
    assert 4.9 <= recorded["show"][0] <= 5.0
    assert 0 < recorded["set"][0] <= recorded["show"][0] - 0.1


def test_deliver_sink_deadline_expired_refuses_without_calls(
        tmp_path, monkeypatch, capsys):
    """Пункт 9: срок программы истёк — доставка отказывает до замка и до
    любых вызовов стока."""
    recorded = _record_delivery(monkeypatch, tmp_path)
    registry = {"sink": {"worktree": "name:fake-wt"}}
    assert hw_duties.deliver_sink(registry, None, "строка",
                                   deadline=time.monotonic() - 1.0) is False
    assert recorded == {}    # ни замка, ни show, ни set
    assert "срок" in capsys.readouterr().err


def test_deliver_sink_without_deadline_keeps_watchdog_timeouts(
        tmp_path, monkeypatch):
    """Пункт 9: сторож дел (вызов без срока) — прежние таймауты: ожидание
    замка до SINK_LOCK_TIMEOUT_S, show и set до SINK_TIMEOUT_S."""
    recorded = _record_delivery(monkeypatch, tmp_path)
    registry = {"sink": {"worktree": "name:fake-wt"}}
    assert hw_duties.deliver_sink(registry, None, "тревога")
    left = recorded["lock_deadline"] - time.monotonic()
    assert 0 < left <= hw_duties.SINK_LOCK_TIMEOUT_S
    assert left > hw_duties.SINK_LOCK_TIMEOUT_S - 1.0   # почти весь бюджет замка
    assert recorded["show"] == [hw_duties.SINK_TIMEOUT_S]
    assert recorded["set"] == [hw_duties.SINK_TIMEOUT_S]


def test_busy_sink_lock_keeps_alert_pending_then_delivers(
        tmp_path, monkeypatch, capsys):
    """Пункт 11: замок карточки занят дольше ожидания — сторож оставляет
    тревогу в pending и возвращает ошибку (OnFailure); следующая успешная
    проверка доставляет её."""
    monkeypatch.setattr(hw_duties, "SINK_LOCK_TIMEOUT_S", 0.2)
    install_orca(tmp_path, monkeypatch, comment="")
    reg = default_sink_registry(tmp_path)
    lock = tmp_path / "duties" / "sink.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    held = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        with pytest.raises(hw_duties.DutiesError, match="сток не принял"):
            hw_duties.cmd_check(reg["path"], tmp_path / "sd", now=NOON)
        state = alerts_state(tmp_path)
        assert "alpha:failed" in state["pending"] and state["sent"] == {}
        assert orca_calls(tmp_path) == []   # замок не взят: ни show, ни set
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        os.close(held)
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", now=NOON + 1800)
    state = alerts_state(tmp_path)
    assert state["pending"] == {} and "alpha:failed" in state["sent"]
    assert len(orca_set_comments(tmp_path)) == 1


# --- CLI hw-run ----------------------------------------------------------------------------------


def test_cli_check_passes_sink_and_refuses_bad_registry(tmp_path, capsys, monkeypatch):
    # часы закреплены: в ночное окно (22:00–07:00 Paris) не-прод тревога откладывается,
    # и тест без этого падал каждую ночь
    monkeypatch.setattr(hw_duties, "_now", lambda: NOON)
    sink = sink_script(tmp_path)
    reg_path = write_registry(tmp_path, [duty()])
    state_dir = tmp_path / "sd"
    hw_duties.run_due(hw_duties.load_registry(reg_path), failing_state(),
                      NOON, state_dir=state_dir,
                      runner=lambda command, timeout_s: {"rc": 2})
    code = hw_run.main(["duties", "check", "--registry", str(reg_path),
                        "--state-dir", str(state_dir), "--sink-cmd", sink])
    assert code == 0
    assert capsys.readouterr().out == ""  # stdout — только сток
    assert len(sink_lines(tmp_path)) == 1
    code = hw_run.main(["duties", "check", "--registry", str(tmp_path / "absent.yaml"),
                        "--state-dir", str(state_dir)])
    assert code == 2
    assert "не читается" in capsys.readouterr().out


def test_cli_run_prints_summary(tmp_path, capsys):
    reg_path = write_registry(tmp_path, [duty()])
    code = hw_run.main(["duties", "run", "--registry", str(reg_path),
                        "--state-dir", str(tmp_path / "sd")])
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["ran"][0]["name"] == "alpha" and summary["total"] == 1
    assert (tmp_path / "sd" / "alpha.json").exists()


def test_cmd_check_keeps_stdout_clean(tmp_path, capsys):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink_script(tmp_path), now=NOON)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "тревог 1" in captured.err


def test_format_message_is_one_line():
    message = hw_duties.format_message(
        [{"duty": "a", "kind": "failed", "detail": "код 2\nс продолжением"}])
    assert "\n" not in message
    assert message.startswith("hw-run duties: тревог 1: [a] failed:")


def test_default_registry_ships_watchdog_entry():
    reg = hw_duties.load_registry()  # реальный файл реестра этого чекаута
    names = [d["name"] for d in reg["duties"]]
    assert names[0] == "duties-check" and len(names) == len(set(names))
    assert {"gbrain-maintain", "gbrain-mirror-prune"} <= set(names)
    first = reg["duties"][0]
    assert first["every_s"] == DAY and first["prod"] is False
    assert first["command"][-2:] == ["duties", "check"]
    assert reg["sink"].get("worktree")


def test_default_sink_selector_is_orca_path_with_home_expanded(tmp_path, monkeypatch):
    """Живая проверка 27.11: голое имя 'hollywool-agents' Orca отвергает (selector_not_found)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    install_orca(tmp_path, monkeypatch, comment="")
    reg = {"sink": {"worktree": "path:~/Dev/hollywool-agents"}}
    argv = hw_duties.sink_argv(reg, None, "текст")
    assert argv[:5] == ["orca", "worktree", "set", "--worktree", f"path:{tmp_path}/Dev/hollywool-agents"]


def test_checked_in_registry_uses_a_valid_orca_selector():
    reg = hw_duties.load_registry(None)
    assert reg["sink"]["worktree"].split(":", 1)[0] in {"path", "id", "name", "branch", "identity"}


def test_midnight_only_checks_keep_pending_until_the_morning_tick(tmp_path):
    """Codex PR #628: ночной цикл идёт только в 00:00 (окно тишины). Отложенное не
    теряется за 7+ ночей и уходит одним сообщением на утреннем такте доставки."""
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    write_state(tmp_path, failing_state())
    sink = sink_script(tmp_path)
    midnight = ts(2026, 12, 2, 0, 0)
    for night in range(9):
        hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=midnight + night * DAY)
    assert sink_lines(tmp_path) == []
    assert "alpha:failed" in alerts_state(tmp_path)["pending"]
    morning_tick = midnight + 8 * DAY + 7 * HOUR + 5 * 60
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=morning_tick)
    lines = sink_lines(tmp_path)
    assert len(lines) == 1 and "[alpha] failed" in lines[0]


def test_morning_delivery_unit_runs_only_the_check():
    """Утренний такт только доставляет тревоги: дела реестра по-прежнему запускает night."""
    units = Path(__file__).resolve().parents[3] / "orchestration" / "systemd-user"
    timer = (units / "hw-run-duties-check.timer").read_text(encoding="utf-8")
    service = (units / "hw-run-duties-check.service").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 07:05:00 Europe/Paris" in timer
    exec_lines = [ln for ln in service.splitlines() if ln.startswith("ExecStart=")]
    assert len(exec_lines) == 1 and exec_lines[0].endswith("hw-run duties check")
    installer = (units / "install_hw_run_night.sh").read_text(encoding="utf-8")
    assert "hw-run-duties-check.timer" in installer


def test_pending_alert_survives_a_week_of_sink_failures(tmp_path):
    """Codex PR #628 круг 2 (review184: сбой к утру доставки ещё жив — иначе бы отложенное
    выбросили как исправленное): отложенная тревога не пропадает по сроку — уходит, как
    только сток снова принимает."""
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    (tmp_path / "sd").mkdir()
    held = {"key": "alpha:failed", "duty": "alpha", "kind": "failed", "detail": "код 2",
            "prod": False, "held_at": NOON}
    (tmp_path / "sd" / hw_duties.ALERTS_FILE).write_text(
        json.dumps({"pending": {"alpha:failed": held}, "sent": {}}), encoding="utf-8")
    later = NOON + 8 * DAY
    write_state(tmp_path, failing_state(last_started=later - HOUR, last_finished=later - HOUR,
                                        last_success=later - 47 * HOUR))
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink_script(tmp_path), now=later)
    lines = sink_lines(tmp_path)
    assert len(lines) == 1 and "alpha" in lines[0]


def test_resolved_held_alert_is_not_delivered_in_the_morning(tmp_path):
    """review184: тревога, отложенная на ночь, чьё условие к утру уже исправлено,
    не доставляется: из pending выбрасываются ключи, которых нет в текущих тревогах."""
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    write_state(tmp_path, failing_state())
    sink = sink_script(tmp_path)
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NIGHT)
    assert "alpha:failed" in alerts_state(tmp_path)["pending"]
    write_state(tmp_path, st("alpha", last_started=MORNING - HOUR, last_finished=MORNING - HOUR,
                             last_rc=0, last_ok=True, last_success=MORNING - HOUR))
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=MORNING)
    assert sink_lines(tmp_path) == [], "исправленная к утру тревога доставлена"
    assert alerts_state(tmp_path)["pending"] == {}


# --- круг 6: при слиянии ничего не пропадает молча -----------------------------------------------------


@pytest.mark.parametrize("old", ["", "Ночь 2026-12-11: НЕ зелёное — x", "старое " * 400])
def test_merge_comment_sweep_never_drops_silently(old):
    """Круг 6: перебор длин нового текста вокруг лимита (включая ровно
    CARD_COMMENT_MAX, сценарий ревью). Результат не длиннее лимита; если он
    отличается от полного слияния, в нём есть видимая пометка; начало нового
    текста сохраняется."""
    limit = hw_duties.CARD_COMMENT_MAX
    mark = hw_duties.CLIP_MARK
    lengths = sorted({limit - len(old) - 3, limit - len(old) - 2, limit - len(old) - 1,
                      limit - len(mark) - 1, limit - len(mark), limit - len(mark) + 1,
                      limit - 1, limit, limit + 1})
    for n in (n for n in lengths if n > 50):
        message = _sized("hw-run duties: тревог 1: ", n)
        out = hw_duties.merge_comment(message, old)
        full = message + "\n\n" + old if old else message
        assert len(out) <= limit, n
        if out != full:
            assert out.endswith("…") or out.endswith(mark), n
        assert out.startswith(message[:limit - len(mark)]), n


# --- Долг #639: таймаут гасит всю группу дела; нечитаемое состояние — не overdue ---


def test_run_timeout_kills_grandchild(tmp_path):
    marker = tmp_path / "grandchild.pid"
    script = (f"sleep 30 & echo $! > {marker}; wait")
    reg = hw_duties.load_registry(
        write_registry(tmp_path, [duty(command=["sh", "-c", script], timeout_s=1)]))
    out = hw_duties.run_due(reg, {}, NOON, state_dir=tmp_path / "sd")
    assert out["ran"][0]["timeout"] is True
    pid = int(marker.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except FileNotFoundError:
            break
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"внук {pid} пережил таймаут дела")


def test_unreadable_state_alerts_state_unreadable_not_overdue(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    sd = tmp_path / "sd"
    sd.mkdir(mode=0o700)
    (sd / "alpha.json").write_text("{broken", encoding="utf-8")
    alerts = hw_duties.check(reg, hw_duties.load_state(sd), NOON)
    assert [a["kind"] for a in alerts] == ["state_unreadable"]
    assert "битый JSON" in alerts[0]["detail"]


def test_state_readable_again_restores_usual_alerts(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    sd = tmp_path / "sd"
    sd.mkdir(mode=0o700)
    (sd / "alpha.json").write_text(json.dumps(
        {"last_started": NOON, "last_ok": False, "last_rc": 2, "last_success": NOON}),
        encoding="utf-8")
    alerts = hw_duties.check(reg, hw_duties.load_state(sd), NOON)
    assert [a["kind"] for a in alerts] == ["failed"]


def test_unreadable_blip_does_not_resend_old_failure(tmp_path):
    """Заметка ревью #837: разовая ошибка чтения не сбрасывает отметку sent."""
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    sink = sink_script(tmp_path)
    write_state(tmp_path, failing_state())
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON)
    good = (tmp_path / "sd" / "alpha.json").read_text(encoding="utf-8")
    (tmp_path / "sd" / "alpha.json").write_text("{broken", encoding="utf-8")
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON + 600)
    assert "alpha:failed" in alerts_state(tmp_path)["sent"]
    (tmp_path / "sd" / "alpha.json").write_text(good, encoding="utf-8")
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON + 1200)
    lines = sink_lines(tmp_path)
    assert sum("[alpha] failed" in line for line in lines) == 1
    assert sum("state_unreadable" in line for line in lines) == 1


def test_non_utf8_state_is_unreadable_not_crash(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    sd = tmp_path / "sd"
    sd.mkdir(mode=0o700)
    (sd / "alpha.json").write_bytes(b"\xff\xfe{")
    alerts = hw_duties.check(reg, hw_duties.load_state(sd), NOON)
    assert [a["kind"] for a in alerts] == ["state_unreadable"]
    assert "UTF-8" in alerts[0]["detail"]


def test_night_pending_failed_waits_while_state_unreadable(tmp_path):
    """Заметка ревью #837 (круг 2): утром при нечитаемом состоянии отложенный failed не уходит."""
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    sink = sink_script(tmp_path)
    write_state(tmp_path, failing_state())
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NIGHT)
    assert "alpha:failed" in alerts_state(tmp_path)["pending"]
    good = (tmp_path / "sd" / "alpha.json").read_text(encoding="utf-8")
    (tmp_path / "sd" / "alpha.json").write_text("{broken", encoding="utf-8")
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=MORNING)
    lines = sink_lines(tmp_path)
    assert len(lines) == 1 and "state_unreadable" in lines[0] and "[alpha] failed" not in lines[0]
    assert "alpha:failed" in alerts_state(tmp_path)["pending"]
    (tmp_path / "sd" / "alpha.json").write_text(good, encoding="utf-8")
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=MORNING + 600)
    lines = sink_lines(tmp_path)
    assert sum("[alpha] failed" in line for line in lines) == 1


def test_unreadable_state_keeps_only_state_bound_sent_keys(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty()]))
    sd = tmp_path / "sd"
    sd.mkdir(mode=0o700)
    (sd / "alpha.json").write_text("{broken", encoding="utf-8")
    (sd / hw_duties.ALERTS_FILE).write_text(json.dumps({
        "sent": {"alpha:failed": NOON - 60, "alpha:over_limit": NOON - 60,
                 "alpha:consumer_missing": NOON - 60},
        "pending": {}}), encoding="utf-8")
    hw_duties.cmd_check(reg["path"], sd, sink_cmd=sink_script(tmp_path), now=NOON)
    sent = alerts_state(tmp_path)["sent"]
    assert "alpha:failed" in sent
    assert "alpha:over_limit" not in sent and "alpha:consumer_missing" not in sent


# --- находки дел (findings: true) -----------------------------------------------------------------


def _finding_run(tmp_path, text, now, rc=0):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty(findings=True, every="1h")]))
    state = hw_duties.load_state(tmp_path / "sd")
    hw_duties.run_due(reg, state, now, state_dir=tmp_path / "sd",
                      runner=lambda command, timeout_s: {"rc": rc, "stdout": text})
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink_script(tmp_path), now=now)
    return sink_lines(tmp_path)


def test_finding_is_sent_once_and_changed_set_is_a_new_alert(tmp_path):
    assert _finding_run(tmp_path, "", NOON) == []
    lines = _finding_run(tmp_path, "упала a\n", NOON + 2 * HOUR)
    assert len(lines) == 1 and "[alpha] found: упала a" in lines[0]
    assert len(_finding_run(tmp_path, "упала a\n", NOON + 4 * HOUR)) == 1  # тот же набор молчит
    lines = _finding_run(tmp_path, "упали a, b", NOON + 6 * HOUR)
    assert len(lines) == 2 and "упали a, b" in lines[1]  # прежняя ещё открыта, новая дошла
    assert len(_finding_run(tmp_path, "", NOON + 8 * HOUR)) == 2
    assert len(_finding_run(tmp_path, "упала a", NOON + 9 * HOUR)) == 3  # вернулась после починки


def test_failed_probe_reports_failure_and_keeps_the_finding(tmp_path):
    _finding_run(tmp_path, "упала a", NOON)
    lines = _finding_run(tmp_path, "мусор", NOON + 2 * HOUR, rc=2)
    assert len(lines) == 2 and "[alpha] failed: " in lines[1] and "мусор" not in lines[1]
    assert json.loads((tmp_path / "sd" / "alpha.json").read_text())["last_finding"] == "упала a"


def test_night_finding_waits_for_morning(tmp_path):
    night = ts(2026, 12, 2, 0, 0)
    assert _finding_run(tmp_path, "упала a", night) == []
    reg = hw_duties.load_registry(tmp_path / "duties.yaml")
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink_script(tmp_path),
                        now=night + 7 * HOUR + 300)
    assert len(sink_lines(tmp_path)) == 1


def test_unreadable_state_keeps_sent_finding(tmp_path):
    _finding_run(tmp_path, "упала a", NOON)
    path = tmp_path / "sd" / "alpha.json"
    good = path.read_text()
    path.write_text("{битое")
    reg = hw_duties.load_registry(tmp_path / "duties.yaml")
    sink = sink_script(tmp_path)
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON + 60)
    path.write_text(good)
    hw_duties.cmd_check(reg["path"], tmp_path / "sd", sink_cmd=sink, now=NOON + 120)
    assert sum("found" in line for line in sink_lines(tmp_path)) == 1


def test_execute_captures_large_stdout_only_for_findings():
    command = [sys.executable, "-c", "print('я' * 300000)"]
    for findings in (True, False):
        out = hw_duties._execute({"command": command, "timeout_s": 30, "findings": findings})
        assert out["rc"] == 0 and ("stdout" in out) is findings
        assert len(out.get("stdout", "")) <= hw_duties.FINDING_READ_MAX


def test_oversized_output_is_a_failed_check_and_keeps_the_alert(tmp_path, monkeypatch):
    monkeypatch.setattr(hw_duties, "FINDING_READ_MAX", 100)
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty(findings=True, every="1h")]))
    for size, ok in ((100, True), (101, False)):
        reg["duties"][0]["command"] = [sys.executable, "-c", f"print('x' + ' ' * {size - 2})"]
        result = hw_duties._execute(reg["duties"][0])
        assert hw_duties._evaluate(reg["duties"][0], result)[0] is ok, size
    # весь путь: прежняя находка остаётся, а сбой проверки - отдельная тревога
    _finding_run(tmp_path, "упала a", NOON)
    before = json.loads((tmp_path / "sd" / "alpha.json").read_text())
    hw_duties.run_due(reg, hw_duties.load_state(tmp_path / "sd"), NOON + 2 * HOUR, state_dir=tmp_path / "sd")
    alerts = {a["kind"]: a["detail"] for a in hw_duties.check(
        reg, hw_duties.load_state(tmp_path / "sd"), NOON + 2 * HOUR)}
    assert before["last_finding"] == alerts["found"] == "упала a"
    assert "вывод больше" in alerts["failed"]


@pytest.mark.parametrize("count", [1, 2, 3, 5])
def test_long_findings_of_several_duties_all_fit_the_card(tmp_path, count):
    names = [f"duty{i}" for i in range(count)]
    reg = hw_duties.load_registry(write_registry(
        tmp_path, [duty(name=name, findings=True, every="1h") for name in names]))
    hw_duties.run_due(reg, {}, NOON, state_dir=tmp_path / "sd",
                      runner=lambda command, timeout_s: {"rc": 0, "stdout": "упала " + "x" * 50_000})
    message = hw_duties.format_message(hw_duties.check(reg, hw_duties.load_state(tmp_path / "sd"), NOON))
    assert len(message) < hw_duties.CARD_COMMENT_MAX
    assert all(f"[{name}] found: упала" in message for name in names)


def test_endless_output_is_stopped_before_the_timeout():
    command = [sys.executable, "-c", "import sys\nwhile True: sys.stdout.write('x' * 65536)"]
    started = time.monotonic()
    result = hw_duties._execute({"command": command, "timeout_s": 60, "findings": True})
    assert result == {"rc": None, "overflow": True} and time.monotonic() - started < 20
    assert "вывод больше" in hw_duties._evaluate({"timeout_s": 60, "expect_rc": 0}, result)[1]


def test_silent_duty_with_findings_still_times_out():
    command = [sys.executable, "-c", "import time; time.sleep(30)"]
    assert hw_duties._execute({"command": command, "timeout_s": 0.5, "findings": True}) == {
        "rc": None, "timeout": True}


def test_duty_without_findings_needs_no_temporary_file(monkeypatch):
    def broken(*args, **kwargs):
        raise OSError(28, "нет места")
    monkeypatch.setattr(hw_duties.tempfile, "TemporaryFile", broken)
    assert hw_duties._execute({"command": ["true"], "timeout_s": 30}) == {"rc": 0}
    assert hw_duties._execute({"command": ["true"], "timeout_s": 30, "findings": True})["rc"] is None


def test_nul_byte_in_finding_is_delivered(tmp_path):
    lines = _finding_run(tmp_path, "упала a\0b", NOON)
    assert len(lines) == 1 and "упала a b" in lines[0]


def test_replacement_beyond_the_cut_is_a_new_alert(tmp_path):
    head = "упали: " + "x" * hw_duties.FINDING_MAX
    assert len(_finding_run(tmp_path, head + " a", NOON)) == 1
    lines = _finding_run(tmp_path, head + " b", NOON + 2 * HOUR)
    assert len(lines) == 2 and "список обрезан" in lines[1]


def test_lost_state_and_failed_probe_do_not_resend_the_finding(tmp_path):
    _finding_run(tmp_path, "упала a", NOON)
    (tmp_path / "sd" / "alpha.json").write_text("{битое")
    _finding_run(tmp_path, "", NOON + 2 * HOUR, rc=2)
    lines = _finding_run(tmp_path, "упала a", NOON + 4 * HOUR)
    assert sum("found" in line for line in lines) == 1


def test_findings_must_be_boolean(tmp_path):
    with pytest.raises(hw_duties.DutiesError, match="findings"):
        hw_duties.load_registry(write_registry(tmp_path, [duty(findings="yes")]))


def test_real_registry_has_failed_services_duty():
    reg = hw_duties.load_registry()
    entry = next(d for d in reg["duties"] if d["name"] == "failed-services")
    assert entry["findings"] is True and entry["prod"] is False
    yesterday, today = ts(2026, 12, 21, 0, 2), ts(2026, 12, 22, 0, 1)  # меньше суток
    state = st("failed-services", last_started=yesterday, last_success=yesterday)
    assert entry in hw_duties.due(reg, state, today)
    assert entry not in hw_duties.due(reg, state, yesterday + HOUR)
    assert (Path(hw_duties.__file__).parents[2] / entry["command"][1]).is_file()


def test_report_duty_returns_its_line_without_an_alert(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty(report=True), duty(name="beta")]))
    reg["duties"][0]["command"] = [sys.executable, "-c", "print('удалено 5,\\nзанята 2')"]
    reg["duties"][1]["command"] = [sys.executable, "-c", "print('не нужно')"]
    out = hw_duties.run_due(reg, {}, NOON, state_dir=tmp_path / "sd")
    assert [entry.get("note") for entry in out["ran"]] == ["удалено 5, занята 2", None]
    assert hw_duties.check(reg, hw_duties.load_state(tmp_path / "sd"), NOON) == []


def test_failed_report_duty_has_no_line(tmp_path):
    reg = hw_duties.load_registry(write_registry(tmp_path, [duty(report=True)]))
    out = hw_duties.run_due(reg, {}, NOON, state_dir=tmp_path / "sd",
                            runner=lambda command, timeout_s: {"rc": 1, "stdout": "удалено 5"})
    assert out["ran"][0]["ok"] is False and "note" not in out["ran"][0]


def test_report_must_be_boolean(tmp_path):
    with pytest.raises(hw_duties.DutiesError, match="report"):
        hw_duties.load_registry(write_registry(tmp_path, [duty(report="да")]))


def test_real_tmp_clean_duty_reports_its_count():
    root = Path(__file__).resolve().parents[3]
    reg = hw_duties.load_registry(root / "config" / "regular-duties.yaml")
    assert [d["report"] for d in reg["duties"] if d["name"] == "tmp-clean"] == [True]
