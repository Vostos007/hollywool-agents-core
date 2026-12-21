"""failed_services: серия сбоев считается верно, «не смог узнать» не выдаётся за «всё хорошо».

failing_since проверяется полным перебором историй до 7 запусков против независимого
расчёта. Не проверяется: живой systemd (ответы подставлены).
"""
import itertools
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import failed_services as fs  # noqa: E402

NOW = 1_800_000_000.0


def _events(runs):
    """Журнал от новых к старым по истории запусков, запуск раз в час.

    ok - удачный; fail - упала сама служба (две записи); dep - не выполнена зависимость:
    запуска не было; limit - предел частых запусков: две записи без запуска; gap - от запуска
    ничего не осталось (запись потеряна или запуск отменён через systemctl stop).
    """
    events = []
    for i, kind in enumerate(runs):
        moment = NOW - 3600 * (len(runs) - i)
        if kind == "skip":
            events.append((moment, fs.UNIT_SKIPPED))
        if kind == "ok":
            events.append((moment, fs.UNIT_STARTED))
        if kind in ("fail", "limit"):
            events.append((moment, fs.UNIT_FAILED))
        if kind in ("fail", "limit", "dep"):
            events.append((moment + 1, fs.START_FAILED))
    return events[::-1]


def test_failing_since_every_history_up_to_six_runs():
    for length in range(7):
        for runs in itertools.product(["ok", "fail", "dep", "limit", "skip"], repeat=length):
            tail = list(itertools.takewhile(lambda run: run[1] != "ok", reversed(list(enumerate(runs)))))
            bad = [(i, kind) for i, kind in tail if kind != "skip"]
            expected = NOW - 3600 * (length - bad[-1][0]) + (bad[-1][1] == "dep") if bad else None
            assert fs.failing_since(_events(runs)) == expected, runs


class Fake:
    """Подставные systemctl и journalctl: unit -> (таймер непереходный, состояние, запуски)."""

    def __init__(self, units, scope="--user", fail=None, timers=None):
        self.timers = timers or {}  # таймер -> (состояние, сколько секунд назад сменилось)
        self.units, self.scope, self.fail, self.calls = units, scope, fail, []

    def __call__(self, argv):
        self.calls.append(argv)
        if self.fail and self.fail in argv:
            raise fs.ProbeError("отказ")
        units = self.units if argv[1] == self.scope else {}
        if "list-units" in argv:
            return json.dumps([{"unit": f"{u}.timer"} for u in units])
        if argv[0] == "journalctl":
            runs = units[argv[3].removesuffix(".service")][2]
            text = {fs.UNIT_FAILED: "a: Failed with result", fs.START_FAILED: "Failed to start a", fs.UNIT_STARTED: "Finished a.service - A.",
                    fs.UNIT_SKIPPED: "A was skipped because of an unmet condition check (ExecCondition=)."}
            return "".join(json.dumps({"MESSAGE_ID": fs.UNIT_STARTED if m == fs.UNIT_SKIPPED else m,
                                       "MESSAGE": text[m], "__REALTIME_TIMESTAMP": str(int(t * 1e6))})
                           + "\n" for t, m in _events(runs))
        names = argv[argv.index("--") + 1:]
        assert names, "systemctl show без имён описывает менеджер"
        if names[0].endswith(".timer"):
            return "\n\n".join(f"Id={n}\nUnit={n.removesuffix('.timer')}.service\n"
                               f"ActiveState={self.timers.get(n, ('active',))[0]}\n"
                               f"StateChangeTimestamp=@{int(NOW - self.timers.get(n, (0, 0))[1])}\n"
                               f"Transient={'no' if units[n.removesuffix('.timer')][0] else 'yes'}"
                               for n in names) + "\n"
        rows = []
        for n in names:
            _, state, _, *rest = self.units[n.removesuffix(".service")]
            age, kind, extra = (*rest, *(3600, "oneshot", "")[len(rest):])
            rows.append(f"Id={n}\nType={kind}\n{extra or 'LogLevelMax=-1'}" if "ActiveState" not in argv[argv.index("-p") + 1] else
                        f"ActiveState={state}\nStateChangeTimestamp=@{int(NOW - age)}")
        return "\n\n".join(rows) + "\n"


LONG, SHORT = ["ok"] + ["fail"] * 30, ["ok"] + ["fail"] * 3


@pytest.mark.parametrize("scope,suffix", [("--user", ""), ("--system", " (системная)")])
def test_only_long_failures_of_persistent_timers(scope, suffix):
    fake = Fake({"long": (True, "failed", LONG), "restarting": (True, "activating", LONG),
                 "short": (True, "failed", SHORT), "flapping": (True, "failed", LONG + ["ok", "fail"]),
                 "oneoff": (False, "failed", LONG), "healthy": (True, "inactive", ["ok"] * 30),
                 "never": (True, "failed", ["fail"] * 40),
                 "lost-old": (True, "failed", [], 3 * 86400), "lost-new": (True, "failed", [], 600),
                 # успех 81 час назад, сбой 72 часа назад, о сбое записей нет
                 "lost-tail": (True, "failed", ["ok"] + ["gap"] * 80, 3 * 86400),
                 # давняя серия в журнале и служба в failed: пропажа последней записи ничего не меняет
                 "lost-fresh": (True, "failed", LONG, 600),
                 # служба не запускается: зависимость или Assert; состояние остаётся inactive
                 "dependency": (True, "inactive", ["ok"] + ["dep"] * 30, 31 * 3600),
                 "never-ran": (True, "inactive", ["dep"] * 30, 60),
                 # старая серия, удачный запуск, затем предел частых запусков
                 "limit": (True, "failed", LONG + ["ok", "limit"], 3600),
                 "starting": (True, "activating", [], 600),
                 # зависли: первый запуск и запуск после удачных
                 "hung-first": (True, "activating", [], 3 * 86400),
                 "hung": (True, "activating", ["ok"] * 5 + ["gap"], 3 * 86400),
                 "running": (True, "activating", ["ok"] * 5 + ["gap"], 3600),
                 "oneshot-exited": (True, "active", LONG + ["ok"], 60),
                 # работу пропустило условие: сбои никуда не делись, а здоровая осталась здоровой
                 "skipped": (True, "inactive", LONG + ["skip"], 60),
                 "skipped-fine": (True, "inactive", ["ok", "skip"], 60),
                 # reset-failed: состояние чистое, но удачного запуска не было
                 "reset": (True, "inactive", LONG, 60),
                 "reset-unloaded": (True, "inactive", LONG, 60),
                 # записи о последнем запуске нет: он мог быть удачным, но мог быть и отменён
                 "exited-lost": (True, "active", LONG, 60),
                 "done-lost": (True, "inactive", LONG, 60)}, scope)
    assert fs.survey(NOW, fake)[0] == [n + ".service" + suffix for n in (
        "dependency", "done-lost", "exited-lost", "hung-first", "hung", "long", "lost-fresh", "lost-old", "lost-tail", "never-ran", "never", "reset-unloaded", "reset", "restarting", "skipped")]


def test_failed_timer_is_reported_itself():
    """Нет обязательной зависимости: таймер падает, служба inactive, её журнал пуст."""
    units = {name: (True, "inactive", ["ok"]) for name in ("dead", "fresh", "fine")}
    fake = Fake(units, timers={"dead.timer": ("failed", 2 * 86400), "fresh.timer": ("failed", 600),
                               "fine.timer": ("active", 9 * 86400)})
    assert fs.survey(NOW, fake) == (["dead.timer"], [])


def test_timer_and_service_with_similar_names_differ():
    timer = Fake({"x": (True, "inactive", ["ok"])}, timers={"x.timer": ("failed", 2 * 86400)})
    service = Fake({"x.timer": (True, "failed", LONG)})
    assert fs.survey(NOW, timer) == (["x.timer"], [])
    assert fs.survey(NOW, service) == (["x.timer.service"], [])


def test_long_message_is_requested_in_full():
    fake = Fake({"a": (True, "inactive", ["ok"])})
    assert fs.survey(NOW, fake) == ([], [])
    assert all("--all" in argv for argv in fake.calls if argv[0] == "journalctl")
    # null вместо текста - не пропуск, а отказ проверки
    record = json.dumps({"MESSAGE_ID": fs.UNIT_STARTED, "MESSAGE": None, "__REALTIME_TIMESTAMP": "1"})
    with pytest.raises(AttributeError):
        fs._events("--user", "a.service", lambda argv: record)


@pytest.mark.parametrize("message,kind", [
    ("Finished a.service - Finished jobs cleanup.", fs.UNIT_STARTED),
    ("Finished Finished jobs cleanup.", fs.UNIT_STARTED),  # StatusUnitFormat=description
    ("Finished jobs cleanup was skipped because of an unmet condition check (ConditionPathExists=/x).", fs.UNIT_SKIPPED),
    ("Finished jobs cleanup was skipped because no trigger condition checks were met.", fs.UNIT_SKIPPED),
    ("Finished jobs cleanup skipped, unmet condition check ConditionPathExists=/x", fs.UNIT_SKIPPED),
    ("Finished jobs cleanup skipped, no trigger condition checks were met.", fs.UNIT_SKIPPED),
    ("a.service - Finished jobs cleanup skipped, unmet condition check ConditionPathExists=/x", fs.UNIT_SKIPPED),
    ("a.service - A was skipped because of an unmet condition check (ConditionPathExists=/x).", fs.UNIT_SKIPPED),
])
def test_skip_is_not_success_whatever_the_description(message, kind):
    record = json.dumps({"MESSAGE_ID": fs.UNIT_STARTED, "MESSAGE": message, "__REALTIME_TIMESTAMP": "1000000"})
    assert fs._events("--user", "a.service", lambda argv: record) == [(1.0, kind)]


def test_other_service_types_are_named_not_guessed(monkeypatch, capsys):
    fake = Fake({"broken": (True, "failed", LONG), "daemon": (True, "active", ["ok"], 60, "simple"),
                 "idle": (True, "inactive", [], 60, "simple"), "absent": (True, "inactive", [], 60, ""),
                 "stop": (True, "failed", ["ok"], 60, "oneshot", "LogLevelMax=-1\nExecStopPost={ path=/bin/false }"),
                 # сбой виден, а удачные запуски после него в журнал не попали
                 "quiet": (True, "inactive", ["fail"] + ["gap"] * 30, 60, "oneshot", "LogLevelMax=4"),
                 "info": (True, "inactive", ["ok"], 60, "oneshot", "LogLevelMax=6"),
                 "fine": (True, "inactive", ["ok"])})
    monkeypatch.setattr(fs, "survey", lambda now, real=fs.survey: real(NOW, fake))
    assert fs.main() == 0
    assert capsys.readouterr().out == ("не работают дольше суток (1): broken.service; "
                                       "не проверяются, устройство службы сложнее разового запуска (5): "
                                       "absent.service, daemon.service, idle.service, quiet.service, stop.service\n")


def _timeline(kinds):
    """Жизнь службы по шагам: (состояние, журнал от новых к старым, верный ответ, смена состояния)."""
    steps, events, since, changed = [], [(-9.0, fs.UNIT_FAILED)], -9.0, -9.0

    def step(state):
        nonlocal changed
        if not steps or steps[-1][0] != state:
            changed = len(steps)
        steps.append((state, tuple(events), since, changed))

    def log(kind):
        nonlocal since
        events.insert(0, (len(steps), kind))
        if kind == fs.UNIT_STARTED:
            since = None
        elif kind in fs.FAILURES and since is None:
            since = len(steps)

    step("failed")
    for kind in kinds:
        if kind in ("condition", "dependency"):  # запуска нет, состояние прежнее
            log(fs.UNIT_SKIPPED if kind == "condition" else fs.START_FAILED)
            step(steps[-1][0])
            continue
        if kind == "limit":  # предел частых запусков
            log(fs.UNIT_FAILED)
            step("failed")
            continue
        step("activating")
        if kind == "stopped":  # systemctl stop посреди работы: записи об итоге нет
            step("inactive")
            continue
        log(fs.UNIT_STARTED if kind == "ok" else fs.UNIT_FAILED)
        # retry: Restart=on-failure, ожидание перезапуска
        step({"ok": "inactive", "retry": "activating"}.get(kind, "failed"))
        if kind == "reset":  # systemctl reset-failed: сбой был, а состояние inactive
            step("inactive")
    return steps


def test_every_interleaving_of_reads_and_runs(monkeypatch):
    """Полный перебор: истории до 4 запусков, все моменты чтения журнала и состояния.

    Ответ либо был правдой в момент чтения журнала, либо называет сбой, начавшийся
    позже этого чтения (до суток ему далеко), либо это начало ещё идущего запуска.
    """
    checked = 0
    monkeypatch.setattr(fs, "_events", lambda scope, unit, run: run("journal"))
    monkeypatch.setattr(fs, "_show", lambda scope, props, units, run: [run("show")])
    kinds_all = ["ok", "fail", "retry", "reset", "stopped", "limit", "dependency", "condition"]
    for length in range(1, 5):
        for kinds in itertools.product(kinds_all, repeat=length):
            steps = _timeline(kinds)
            for reads in itertools.combinations_with_replacement(range(len(steps)), 2):
                order = iter(reads)

                def read(what):
                    state, events, _, changed = steps[next(order)]
                    return list(events) if what == "journal" else {
                        "ActiveState": state, "StateChangeTimestamp": f"@{changed}"}

                answer = fs.service_since("--user", "a", read)
                truth = steps[reads[0]][2]
                state, _, _, changed = steps[reads[1]]
                running = truth is None and state == "activating" and answer == changed
                assert answer == truth or running or (truth is None and answer > reads[0]), (
                    kinds, reads, answer, truth)
                checked += 1
    assert checked > 100_000


@pytest.mark.parametrize("fail", ["list-units", "show", "journalctl"])
def test_unanswered_probe_is_not_silence(fail, monkeypatch, capsys):
    fake = Fake({"long": (True, "failed", LONG)}, fail=fail)
    if fail == "journalctl":
        fake.fail = "--since"
    monkeypatch.setattr(fs, "survey", lambda now, real=fs.survey: real(NOW, fake))
    assert fs.main() == 2
    out = capsys.readouterr()
    assert out.out == "" and "неизвестно" in out.err


@pytest.mark.parametrize("answer", ["", "Unit=a.service\n", "Unit=a.service\nTransient=no\n\nUnit=b.service\n"])
def test_partial_show_answer_is_an_error(answer):
    with pytest.raises(fs.ProbeError):
        fs._show("--user", "Unit,Transient", ["a.timer", "b.timer"], lambda argv: answer)


def test_nonzero_exit_and_missing_program_are_errors():
    warning = "import sys; print('{}'); print('Journal file is truncated, ignoring', file=sys.stderr)"
    for argv in ([sys.executable, "-c", "raise SystemExit(1)"], ["нет-такой-программы"],
                 [sys.executable, "-c", warning]):
        with pytest.raises(fs.ProbeError):
            fs._run(argv)


def test_text_is_stable_while_the_set_is_the_same(monkeypatch, capsys):
    monkeypatch.setattr(fs, "survey", lambda now: (["a", "b"], []))
    assert fs.main() == 0 and fs.main() == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["не работают дольше суток (2): a, b"] * 2
    monkeypatch.setattr(fs, "survey", lambda now: ([], []))
    assert fs.main() == 0 and capsys.readouterr().out == ""
