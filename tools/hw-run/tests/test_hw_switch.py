"""Смена модели у идущего задания pi: подставной pi говорит по rpc-протоколу JSONL."""

import itertools
import json
import os
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
import test_hw_run  # noqa: E402

@pytest.mark.parametrize("state,event,expected", [
    ("ожидает", "target", "подтверждена"),
    ("ожидает", "unsigned", "model_unverified"),
    ("ожидает", "other", "model_mismatch"),
    ("ожидает", "end", "model_unverified"),
    ("ожидает", "turn_unsigned", "model_unverified"),
    ("ожидает", "end_without_turn", "model_unverified"),
    ("подтверждена", "target", "подтверждена"),
    ("подтверждена", "unsigned", "model_unverified"),
    ("подтверждена", "other", "model_mismatch"),
    *[(state, "storage_failure", "model_unverified") for state in
      ("ожидает", "подтверждена", "model_unverified", "model_mismatch")],
    ("model_unverified", "target", "model_unverified"),
    ("model_unverified", "unsigned", "model_unverified"),
    ("model_unverified", "other", "model_mismatch"),
    *[("model_mismatch", event, "model_mismatch") for event in ("target", "unsigned", "other", "end")],
])
def test_transition_table(state, event, expected):
    import hw_switch
    assert hw_switch.next_state(state, event) == expected


@pytest.mark.parametrize("events", [seq for n in range(1, 4)
                                    for seq in itertools.product(("target", "unsigned", "other"), repeat=n)])
def test_turn_sequences_keep_worst_state(tmp_path, events):
    import hw_switch
    driver = hw_switch.Driver(None, tmp_path, "", "initial")
    _queue_switch(driver)
    driver._event({"type": "response", "id": "hw-switch-1", "success": True})
    for event in events:
        driver._event(_msg("message_start"))
        driver._event(_msg("message_end", model={"target": "new-model", "unsigned": None, "other": "alien"}[event]))
    expected = (hw_switch.MISMATCH if "other" in events else
                hw_switch.UNVERIFIED if "unsigned" in events else hw_switch.CONFIRMED)
    assert driver.switches[0]["state"] == expected
    assert driver.final_key() == ("new" if expected == hw_switch.CONFIRMED else "initial")
    assert hw_switch.confirmed_key(tmp_path) == ("new" if expected == hw_switch.CONFIRMED else None)


def test_record_write_failure_never_sends_command(tmp_path, monkeypatch):
    import hw_switch
    driver = hw_switch.Driver(None, tmp_path, "", "initial", resolve=lambda key: {
        "provider": "test", "quota": "test", "quota_key": "test", "resolved_model_id": "new-model"})
    hw_switch.write_private_json(tmp_path / hw_switch.REQUEST, {"id": "x", "to_key": "new"})
    real = hw_switch.write_private_json
    def fail_record(path, data):
        if path.name == hw_switch.RECORD:
            raise OSError("disk full")
        real(path, data)
    monkeypatch.setattr(hw_switch, "write_private_json", fail_record)
    driver._take_request()
    reply = json.loads(hw_switch.reply_path(tmp_path, "x").read_text())
    assert reply["ok"] is False and "disk full" in reply["reason"]
    assert not driver._out and not (tmp_path / hw_switch.RECORD).exists()
    assert driver._record is None and driver.switches == [] and driver.plans == {} and driver._sent is None


@pytest.mark.parametrize("phase", ["turn", "response", "settle"])
def test_later_record_write_failure_is_unverified(tmp_path, monkeypatch, phase):
    import hw_switch
    driver = hw_switch.Driver(None, tmp_path, "", "initial")
    _queue_switch(driver)
    real = hw_switch.write_private_json
    def fail_record(path, data):
        if path.name == hw_switch.RECORD:
            raise OSError("disk full")
        real(path, data)
    monkeypatch.setattr(hw_switch, "write_private_json", fail_record)
    if phase == "turn":
        driver._event(_msg("message_start"))
        driver._event(_msg("message_end", model="new-model"))
    elif phase == "response":
        driver._response({"id": "hw-switch-1", "success": False})
    else:
        driver._settle()
    assert driver.switches[0]["state"] == hw_switch.UNVERIFIED
    assert driver.final_key() == "initial"
    assert driver.switches[0]["storage_failed"] is True


@pytest.mark.parametrize("model", [None, "alien"])
def test_retry_degradation_uses_original_key(tmp_path, model):
    import hw_switch
    first = hw_switch.Driver(None, tmp_path, "", "initial")
    _queue_switch(first)
    first._event(_msg("message_start"))
    first._event(_msg("message_end", model="new-model"))
    retry = hw_switch.Driver(None, tmp_path, "", "new")
    retry._event(_msg("message_start"))
    retry._event(_msg("message_end", model=model))
    assert retry.final_key() == "initial"


@pytest.mark.parametrize("model", [None, "alien"])
def test_failed_degradation_revokes_disk_confirmation(tmp_path, monkeypatch, model):
    import hw_switch
    driver = hw_switch.Driver(None, tmp_path, "", "initial")
    _queue_switch(driver)
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end", model="new-model"))
    assert hw_switch.confirmed_key(tmp_path) == "new"
    monkeypatch.setattr(hw_switch, "write_private_json", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end", model=model))
    assert driver.final_key() == "initial"
    assert hw_switch.confirmed_key(tmp_path) is None


@pytest.mark.parametrize("state", ["ожидает", "подтверждена", "model_unverified", "model_mismatch"])
@pytest.mark.parametrize("write_ok,truncate_ok,unlink_ok", list(itertools.product([False, True], repeat=3)))
def test_disk_outcomes_preserve_switch_budget(tmp_path, monkeypatch, state, write_ok, truncate_ok, unlink_ok):
    import hw_switch
    driver = hw_switch.Driver(None, tmp_path, "", "initial", resolve=lambda key: dict(PLAN))
    _queue_switch(driver)
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end", model="new-model"))
    driver._record["state"] = state
    write = hw_switch.write_private_json
    truncate = hw_switch.os.ftruncate
    unlink = hw_switch.os.unlink
    def write_record(path, data):
        if path.name == hw_switch.RECORD and not write_ok:
            raise OSError("write failure")
        return write(path, data)
    def truncate_record(fd, size):
        if not truncate_ok:
            raise OSError("truncate failure")
        return truncate(fd, size)
    def unlink_record(path, *args, **kwargs):
        if Path(path) == tmp_path / hw_switch.RECORD and not unlink_ok:
            raise OSError("unlink failure")
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(hw_switch, "write_private_json", write_record)
    monkeypatch.setattr(hw_switch.os, "ftruncate", truncate_record)
    monkeypatch.setattr(hw_switch.os, "unlink", unlink_record)
    driver._store()
    assert driver.final_key() == ("new" if write_ok and state == hw_switch.CONFIRMED else "initial")
    if write_ok or truncate_ok:
        assert hw_switch.confirmed_key(tmp_path) == ("new" if write_ok and state == hw_switch.CONFIRMED else None)
    before = bytes(driver._out)
    write(tmp_path / hw_switch.REQUEST, {"id": "second", "to_key": "another"})
    driver._take_request()
    assert bytes(driver._out) == before
    reply = json.loads(hw_switch.reply_path(tmp_path, "second").read_text())
    assert reply["ok"] is False
    record, error = hw_switch.read_record(tmp_path)
    assert error or record and record.get("count", 1) == 1


def test_live_driver_rejects_second_switch_if_record_disappears(tmp_path):
    import hw_switch
    driver = hw_switch.Driver(None, tmp_path, "", "initial", resolve=lambda key: dict(PLAN))
    _queue_switch(driver)
    (tmp_path / hw_switch.RECORD).unlink()
    before = bytes(driver._out)
    hw_switch.write_private_json(tmp_path / hw_switch.REQUEST, {"id": "second", "to_key": "another"})
    driver._take_request()
    assert bytes(driver._out) == before
    assert json.loads(hw_switch.reply_path(tmp_path, "second").read_text())["reason"] == hw_switch.SECOND_SWITCH


def test_retry_prefers_revoked_memory_if_disk_cannot_be_changed(tmp_path, monkeypatch):
    import hw_switch
    driver = hw_switch.Driver(None, tmp_path, "", "initial")
    _queue_switch(driver)
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end", model="new-model"))
    monkeypatch.setattr(hw_switch, "write_private_json", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    real_open = hw_switch.os.open
    def fail_record_open(path, flags, *args):
        if Path(path) == tmp_path / hw_switch.RECORD and flags & os.O_WRONLY:
            raise OSError("read only")
        return real_open(path, flags, *args)
    monkeypatch.setattr(hw_switch.os, "open", fail_record_open)
    monkeypatch.setattr(hw_switch.os, "unlink", lambda *args: (_ for _ in ()).throw(OSError("read only")))
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end", model=None))
    assert hw_switch.confirmed_key(tmp_path) == "new"  # диск недоступен для исправления
    retry = hw_switch.Driver(None, tmp_path, "", "initial", inherited_record=dict(driver.switches[0]))
    assert retry.final_key() == "initial"


FAKE_PI = r'''#!/usr/bin/env python3
import json, os, sys, threading, time

args = sys.argv
model = args[args.index("--model") + 1]
mode = args[args.index("--mode") + 1]
# уровень — из своих же аргументов: настоящий pi показывает в message_end уровень запуска
thinking = args[args.index("--thinking") + 1] if "--thinking" in args else None
log = os.environ.get("FAKE_PI_LOG")
turns = int(os.environ.get("FAKE_PI_TURNS", "3"))
delay = float(os.environ.get("FAKE_PI_DELAY", "0.4"))
marker = os.environ.get("FAKE_PI_FIRST_MARKER")  # первый процесс помечает себя: попытка 1 против повтора
first_run = not (marker and os.path.exists(marker))
if marker and first_run:
    open(marker, "w").close()
refuse_last = first_run and os.environ.get("FAKE_PI_PREMATURE_FIRST")  # попытка 1 кончается пустым отказом
unsigned_after = os.environ.get("FAKE_PI_UNSIGNED_AFTER")  # ходи после этого номера без подписи модели


def out(obj):
    print(json.dumps(obj), flush=True)


def note(**kw):
    if log:
        with open(log, "a") as fh:
            fh.write(json.dumps({"pid": os.getpid(), "mode": mode, **kw}) + "\n")


def assistant(text, mdl, stop="stop", unsigned=False):
    message = {"role": "assistant", "stopReason": stop, "content": [{"type": "text", "text": text}]}
    if not unsigned:
        message["model"] = mdl  # ход без подписи модели: отдельный отрицательный случай
    if thinking:
        message["thinkingLevel"] = thinking
    return {"type": "message_end", "message": message}


if mode == "json":
    note(kind="oneshot", model=model)
    # Keep the one-shot process alive until the test has attempted the switch.
    gate = os.environ.get("FAKE_PI_GATE")
    deadline = time.monotonic() + 15
    while gate and not os.path.exists(gate) and time.monotonic() < deadline:
        time.sleep(0.02)
    out(assistant("one-shot:" + model, model))
    out({"type": "agent_end"})
    sys.exit(0)

lines, eof = [], threading.Event()
switch_received = threading.Event()
gate = os.environ.get("FAKE_PI_GATE")


def reader():
    for raw in sys.stdin:
        raw = raw.strip()
        if raw:
            lines.append(json.loads(raw))
    eof.set()


threading.Thread(target=reader, daemon=True).start()


def pump():
    global model
    for idx in range(len(lines) - 1, -1, -1):
        cmd = lines[idx]
        if cmd.get("type") != "set_model":
            continue  # prompt забирает wait_prompt: pump трогает только смену модели
        del lines[idx]
        switch_received.set()
        if os.environ.get("FAKE_PI_SETMODEL_FAIL"):
            out({"type": "response", "id": cmd.get("id"), "command": "set_model", "success": False,
                 "error": "model not found"})
        else:
            # as in the real pi: the model changes at once, the confirmation may come later
            model = cmd["modelId"]
            note(kind="set_model", model=model)
            if os.environ.get("FAKE_PI_SETMODEL_SILENT"):
                continue  # модель сменилась, но подтверждение не придёт никогда
            reply = {"type": "response", "id": cmd.get("id"), "command": "set_model", "success": True, "data": {}}
            delay_s = float(os.environ.get("FAKE_PI_SETMODEL_DELAY", "0"))
            if delay_s:
                threading.Timer(delay_s, out, [reply]).start()
            else:
                out(reply)


def wait_prompt():
    """Команда prompt из stdin: первая запускает прогон, после agent_settled новая
    (автопродолжение hw-run) запускает следующий прогон в том же процессе."""
    while not eof.is_set():
        pump()
        for idx, cmd in enumerate(lines):
            if cmd.get("type") == "prompt":
                del lines[idx]
                return cmd
        time.sleep(0.02)
    return None


def final_text(run_no, turn_no, turn_model):
    """Текст последнего хода прогона: сценарий из FAKE_PI_FINAL_TEXTS (JSON-список по номеру
    прогона), отказ первой попытки или обычный turnN:модель."""
    if turn_no != turns:
        return f"turn{turn_no}:{turn_model}"
    texts = os.environ.get("FAKE_PI_FINAL_TEXTS")
    if texts:
        seq = json.loads(texts)
        if run_no <= len(seq):
            return seq[run_no - 1]
    if refuse_last:
        return "Задача не выполнена: реализация не изменена"
    return f"turn{turn_no}:{turn_model}"


run = 0
while True:
    prompt = wait_prompt()
    if prompt is None:
        break
    run += 1
    out({"type": "response", "id": prompt.get("id"), "command": "prompt", "success": True})
    for i in range(1, turns + 1):
        turn_model = model  # a turn that has started finishes on the model it started with
        out({"type": "message_start", "message": {"role": "assistant"}})
        end = time.time() + delay
        while time.time() < end:
            pump()
            time.sleep(0.02)
        if os.environ.get("FAKE_PI_ERROR") and i == turns:
            # Текст отказа — значение FAKE_PI_ERROR: «429» остаётся limit; «429 rate limit…» —
            # rate_limited (вычитание из limit, не расширение через хардкод фейка).
            sys.stderr.write(os.environ["FAKE_PI_ERROR"] + "\n")
            out(assistant("", turn_model, "error"))
            out({"type": "agent_end"})
            out({"type": "agent_settled"})
            sys.exit(1)
        note(kind="turn", turn=i, model=turn_model, run=run)
        text = final_text(run, i, turn_model)
        anomaly = os.environ.get("FAKE_PI_ANOMALY") if i == 4 else None
        # The gated switch is processed between turns one and two.
        if i == 2 and os.environ.get("FAKE_PI_UNSIGNED_FIRST_SWITCH"):
            anomaly = "unsigned"
        if not first_run and i == 3:
            anomaly = os.environ.get("FAKE_PI_RETRY_ANOMALY") or anomaly
        signature = "alien-model" if anomaly == "other" else turn_model
        out(assistant(text, signature, unsigned=anomaly == "unsigned" or
                      (unsigned_after is not None and i > int(unsigned_after))))
        if gate and first_run and i in (1, 2):
            while not os.path.exists(gate) and not eof.is_set() and (i == 2 or not switch_received.is_set()):
                pump()
                time.sleep(0.02)
    out({"type": "agent_end"})
    out({"type": "agent_settled"})
sys.exit(0)
'''

EXTRA = """
      - id: paid-pi
        hw_run:
          cli: pi
          provider: deepseek
          default_model: paid-x
          models:
            paid-x:
              efforts: {}
"""


@pytest.fixture
def swenv(tmp_path, monkeypatch):
    # поддельный pi читает FAKE_* из окружения; правщик получает только WORKER_ENV_ALLOW
    monkeypatch.setattr(hw_run, "WORKER_ENV_ALLOW", hw_run.WORKER_ENV_ALLOW + ("FAKE_PI_ANOMALY","FAKE_PI_DELAY","FAKE_PI_ERROR","FAKE_PI_FINAL_TEXTS","FAKE_PI_FIRST_MARKER","FAKE_PI_GATE","FAKE_PI_LOG","FAKE_PI_PREMATURE_FIRST","FAKE_PI_RETRY_ANOMALY","FAKE_PI_SETMODEL_DELAY","FAKE_PI_SETMODEL_FAIL","FAKE_PI_SETMODEL_SILENT","FAKE_PI_TURNS","FAKE_PI_UNSIGNED_AFTER","FAKE_PI_UNSIGNED_FIRST_SWITCH"))
    roster = tmp_path / "roster.yaml"
    roster.write_text(test_hw_run.ROSTER.replace("  - id: opus\n", textwrap.indent(textwrap.dedent(EXTRA), "  ") + "  - id: opus\n"), encoding="utf-8")
    registry = tmp_path / "models.yaml"
    registry.write_text(
        test_hw_run.synthetic_registry(tmp_path / "base.yaml").read_text(encoding="utf-8")
        + "  paid-x:\n    runtimes: [pi]\n    cost: paid\n",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pi = bin_dir / "pi"
    pi.write_text(FAKE_PI, encoding="utf-8")
    pi.chmod(0o755)
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry))
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path / "jobs"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_PI_LOG", str(tmp_path / "pi.log"))
    monkeypatch.delenv("HW_RUN_PI_ONESHOT", raising=False)
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ())
    return tmp_path


def log_rows(tmp_path):
    path = tmp_path / "pi.log"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


class Live:
    """Запускает задание в потоке и отдаёт его каталог, пока оно идёт."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.result = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        self.result = hw_run.run_task("glm-pi", "три коротких хода", timeout_s=60, start_timeout_s=10)

    def start(self):
        self.thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            jobs = list(hw_run.jobs_root().glob("job-*")) if hw_run.jobs_root().exists() else []
            if jobs and (jobs[0] / "status.json").exists():
                return jobs[0]
            time.sleep(0.05)
        raise AssertionError("задание не началось")

    def wait_turns(self, n):
        deadline = time.time() + 15
        while time.time() < deadline:
            if sum(r.get("kind") == "turn" for r in log_rows(self.tmp)) >= n:
                return
            time.sleep(0.05)
        raise AssertionError("ходы не идут")

    def finish(self):
        self.thread.join(30)
        assert self.result is not None
        return self.result


@pytest.fixture
def gated_live(swenv, monkeypatch):
    gate = swenv / "release-pi"
    monkeypatch.setenv("FAKE_PI_GATE", str(gate))
    live = Live(swenv)
    yield live
    gate.touch()
    if live.thread.ident is not None:
        live.thread.join(30)
        assert not live.thread.is_alive()


def switch(job, key, *extra):
    return hw_run.main(["switch", job.name, "--model-key", key, *extra])


@pytest.mark.parametrize("prompt", ["@file", "-option"])
def test_rpc_sends_original_prompt_with_the_ponytail_and_guardrails_preamble(swenv, monkeypatch, prompt):
    """Школа не доехала — RPC получает преамбулу из ponytail (решение владельца 28.11:
    он в каждом комплекте) и гардрейлов full (спека #659: в каждом комплекте) и исходный
    промпт без изменений; потерянный текст школы не едет."""
    monkeypatch.setattr(hw_run, "ECC_MODE_SKILL", swenv / "missing-skill")  # школа по умолчанию — ecc (#665)
    seen = []
    original = hw_run.hw_switch.Driver
    def capture(proc, job, text, *args, **kwargs):
        seen.append(text)
        return original(proc, job, text, *args, **kwargs)
    monkeypatch.setattr(hw_run.hw_switch, "Driver", capture)
    result = hw_run.run_task("glm-pi", prompt, timeout_s=30)
    assert result["status"] == "ok"
    ponytail = (f"ponytail skill, vendored as {hw_run.PONYTAIL_SKILL_ID}:\n\n"
                f"{hw_run.PONYTAIL_SKILL.read_text(encoding='utf-8').strip()}\n\n")
    guardrails = (f"{hw_run.KIT_GUARDRAILS_ID.split('@')[0]}, vendored as {hw_run.KIT_GUARDRAILS_ID}:\n\n"
                  f"{hw_run.KIT_GUARDRAILS.read_text(encoding='utf-8').strip()}\n\n")
    runtime_block = hw_run._runtime_context_block(30, hw_run.STALL_TIMEOUT_S)
    assert seen == [ponytail + guardrails + runtime_block + "---\n\n" + prompt]


def test_switch_midrun_same_process_next_turns_on_new_model(swenv, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_PI_TURNS", "5")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    capsys.readouterr()
    assert switch(job, "glm-5.3") == 0
    line = capsys.readouterr().out.strip()
    assert len(line.splitlines()) == 1 and "glm-5.3-flash" in line and "glm-5.3" in line and "хода" in line
    result = live.finish()
    assert result["status"] == "ok" and result["rc"] == 0
    assert result["answer"] == "turn5:glm-5.3"
    turns = [r for r in log_rows(swenv) if r["kind"] == "turn"]
    assert turns[0]["model"] == "glm-5.3-flash" and turns[-1]["model"] == "glm-5.3"
    assert len({r["pid"] for r in log_rows(swenv)}) == 1  # тот же процесс: перезапуска не было
    assert {r["mode"] for r in log_rows(swenv)} == {"rpc"}
    # след: result.json, status.json, журнал событий; итог относится к модели, на которой кончили
    saved = json.loads((job / "result.json").read_text())
    assert saved["model_key"] == "glm-5.3" and saved["switched_from"] == "glm-5.3-flash"
    sw = saved["model_switches"]
    assert len(sw) == 1 and sw[0]["from"] == "glm-5.3-flash" and sw[0]["to"] == "glm-5.3" and sw[0]["at"] and sw[0]["by"]
    assert json.loads((job / "status.json").read_text())["switches"][0]["to"] == "glm-5.3"
    events = (Path(os.environ["XDG_STATE_HOME"]) / "hw-run").rglob("*")
    assert any("model_switch" in p.read_text() for p in events if p.is_file() and p.suffix in (".jsonl", ".json", ".log"))


def test_refusals_leave_the_running_job_alone(swenv, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_PI_TURNS", "4")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    capsys.readouterr()
    assert switch(job, "no-such-model") != 0
    assert "ОТКАЗ" in capsys.readouterr().out
    assert switch(job, "paid-x") != 0
    assert "ОТКАЗ" in capsys.readouterr().out
    result = live.finish()
    assert result["status"] == "ok" and result["answer"] == "turn4:glm-5.3-flash"
    assert "model_switches" not in result
    assert hw_run.main(["switch", job.name, "--model-key", "glm-5.3"]) != 0  # задание уже кончилось
    assert "ОТКАЗ" in capsys.readouterr().out


def craft_job(name, *, state="running", rpc=True, agent="glm-pi"):
    job = hw_run.jobs_root() / name
    hw_run.private_directory(hw_run.jobs_root())
    job.mkdir(mode=0o700)
    hw_run.write_json(job / "request.json", {"agent": agent, "model_key": "x"})
    hw_run.write_json(job / "status.json", {"state": state, "pid": os.getpid(), "runner_pid": os.getpid(),
                                            **({"rpc": True, "model_key": "glm-5.3-flash"} if rpc else {})})
    return job


def test_job_that_is_not_pi_finished_or_old_mode_is_refused(swenv, capsys):
    for name, kwargs, word in (
        ("job-notpi", {"agent": "grok"}, "pi"),
        ("job-done", {"state": "done"}, "кончилось"),
        ("job-old", {"rpc": False}, "старом режиме"),
    ):
        job = craft_job(name, **kwargs)
        assert switch(job, "glm-5.3") != 0
        out = capsys.readouterr().out
        assert "ОТКАЗ" in out and word in out, out
        assert not (job / "switch.request.json").exists()


def test_second_switch_is_refused_with_no_exceptions(swenv, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_PI_TURNS", "8")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    assert switch(job, "glm-5.3") == 0
    capsys.readouterr()
    assert switch(job, "glm-5.3-flash") != 0
    out = capsys.readouterr().out
    assert "ОТКАЗ" in out and "одна замена уже была: дождись конца задания и запусти новое на следующей ступени" in out
    with pytest.raises(SystemExit):  # слова владельца на вторую замену больше нет
        hw_run.main(["switch", job.name, "--model-key", "glm-5.3-flash", "--owner-approved"])
    result = live.finish()
    assert result["status"] == "ok" and result["answer"] == "turn8:glm-5.3"
    assert [s["to"] for s in result["model_switches"]] == ["glm-5.3"]


def test_kill_switch_env_restores_one_shot_mode(swenv, monkeypatch, capsys, gated_live):
    monkeypatch.setenv("HW_RUN_PI_ONESHOT", "1")
    live = gated_live
    job = live.start()
    assert switch(job, "glm-5.3") != 0
    assert "старом режиме" in capsys.readouterr().out
    (swenv / "release-pi").touch()
    result = live.finish()
    assert result["status"] == "ok" and result["answer"] == "one-shot:glm-5.3-flash"
    assert {r["mode"] for r in log_rows(swenv)} == {"json"}
    assert "rpc" not in json.loads((job / "status.json").read_text())


def test_pi_error_on_set_model_keeps_old_model(swenv, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_PI_TURNS", "4")
    monkeypatch.setenv("FAKE_PI_SETMODEL_FAIL", "1")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    capsys.readouterr()
    assert switch(job, "glm-5.3") != 0
    out = capsys.readouterr().out
    assert "ОТКАЗ" in out and "model not found" in out
    assert switch(job, "glm-5.3") != 0  # отправленный запрос потрачен, даже не подтвердившись
    assert "одна замена уже была: дождись конца задания и запусти новое на следующей ступени" in capsys.readouterr().out
    result = live.finish()
    assert result["status"] == "ok" and result["answer"] == "turn4:glm-5.3-flash"
    assert result["model_key"] == "glm-5.3-flash"
    saved = result["model_switches"]
    assert len(saved) == 1 and saved[0]["state"] == "отказ" and "model not found" in saved[0]["reason"]


def test_provider_error_gives_same_category_as_before(swenv, monkeypatch):
    monkeypatch.setenv("FAKE_PI_TURNS", "1")
    monkeypatch.setenv("FAKE_PI_ERROR", "429")
    result = hw_run.run_task("glm-pi", "x", timeout_s=30, start_timeout_s=10)
    assert result["status"] == "failed" and result["reason"] == "limit"


def test_cancel_still_stops_an_rpc_job(swenv, monkeypatch):
    monkeypatch.setenv("FAKE_PI_TURNS", "50")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    hw_run.cancel_job(job)
    result = live.finish()
    assert result["status"] == "failed" and result["reason"] == "cancelled"


def test_limited_provider_is_refused_with_reason(swenv, monkeypatch, capsys, gated_live):
    import limits

    monkeypatch.setenv("FAKE_PI_TURNS", "3")
    live = gated_live
    job = live.start()
    live.wait_turns(1)
    monkeypatch.setattr(limits, "snapshot", lambda cache=True: {"available": True, "accounts": [
        {"provider": None, "active": True, "limited": True, "windows": [], "updated_at": None}]})
    monkeypatch.setattr(limits, "assess", lambda provider, data: {"limited": True, "remaining": 0, "resets_at": "2099-01-01T00:00:00+00:00"})
    capsys.readouterr()
    assert switch(job, "glm-5.3") != 0
    assert "лимит" in capsys.readouterr().out
    (swenv / "release-pi").touch()
    assert live.finish()["status"] == "ok"


def test_scores_record_marks_the_switch(swenv, monkeypatch):
    import hw_scores

    monkeypatch.setenv("FAKE_PI_TURNS", "5")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    assert switch(job, "glm-5.3") == 0
    live.finish()
    rows = [r for r in hw_scores.read_records() if r.get("kind") == "run"]
    assert rows and rows[-1]["model"] == "glm-5.3" and rows[-1]["switched_from"] == "glm-5.3-flash"


def wait_for(predicate, seconds=5.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_forged_request_file_is_rechecked_by_the_runner(swenv, monkeypatch):
    import hw_switch

    monkeypatch.setenv("FAKE_PI_TURNS", "4")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    hw_switch.write_private_json(job / hw_switch.REQUEST, {
        "id": "forged", "to_key": "paid-x", "provider": "deepseek", "model_id": "paid-x", "by": "x"})
    reply_path = hw_switch.reply_path(job, "forged")
    assert wait_for(reply_path.exists)
    reply = json.loads(reply_path.read_text())
    assert reply["ok"] is False and reply["request_id"] == "forged"
    result = live.finish()
    assert result["status"] == "ok" and "model_switches" not in result
    assert not [r for r in log_rows(swenv) if r["kind"] == "set_model"]


@pytest.mark.parametrize("kind", ["fifo", "mode644", "symlink"])
def test_request_that_is_not_a_private_regular_file_is_rejected(swenv, monkeypatch, kind):
    import hw_switch

    monkeypatch.setenv("FAKE_PI_TURNS", "4")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    body = json.dumps({"id": "bad", "to_key": "glm-5.3", "provider": "zai-coding-cn", "model_id": "glm-5.3", "by": "x"})
    path = job / hw_switch.REQUEST
    if kind == "fifo":
        os.mkfifo(path, 0o600)
    elif kind == "mode644":
        path.write_text(body)
        path.chmod(0o644)
    else:
        target = swenv / "elsewhere.json"
        target.write_text(body)
        target.chmod(0o600)
        path.symlink_to(target)
    assert wait_for(lambda: (job / hw_switch.REPLY).exists()), "владелец задания завис на подложенном файле"
    assert json.loads((job / hw_switch.REPLY).read_text())["ok"] is False
    result = live.finish()
    assert result["status"] == "ok" and "model_switches" not in result


def _foreign_request_appears(job, import_hw_switch):
    """Пока идёт ожидание, поверх запроса ложится запрос другой команды switch."""
    def run():
        path = job / import_hw_switch.REQUEST
        if wait_for(path.exists):
            import_hw_switch.write_private_json(path, {"id": "other", "to_key": "glm-5.3", "by": "y"})
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_timeout_removes_only_its_own_request(swenv, capsys):
    import hw_switch

    job = craft_job("job-race")
    thread = _foreign_request_appears(job, hw_switch)
    assert switch(job, "glm-5.3", "--wait", "1") != 0
    thread.join(3)
    assert json.loads((job / hw_switch.REQUEST).read_text())["id"] == "other"


def test_reply_without_own_id_is_not_accepted(swenv, capsys):
    import hw_switch

    job = craft_job("job-reply")

    def run():
        if wait_for((job / hw_switch.REQUEST).exists):
            hw_switch.write_private_json(job / hw_switch.REPLY, {"ok": True, "to": "glm-5.3", "from_turn": 1})
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert switch(job, "glm-5.3", "--wait", "1") != 0
    thread.join(3)
    assert "ОТКАЗ" in capsys.readouterr().out


def test_consecutive_replies_do_not_overwrite_each_other(tmp_path):
    import hw_switch

    driver = hw_switch.Driver(None, tmp_path, "", "initial")
    driver._reply(True, request_id="a", to="first")
    driver._reply(False, request_id="b", reason="refused")
    replies = [json.loads(path.read_text()) for path in tmp_path.glob("switch.reply*.json")]
    assert {reply["request_id"] for reply in replies} == {"a", "b"}


def _msg(kind, model=None):
    message = {"role": "assistant"}
    if model is not None:
        message["model"] = model
    return {"type": kind, "message": message}


def _queue_switch(driver, ident="hw-switch-1", to_key="new", model_id="new-model"):
    driver._queue(ident, {"id": ident.removeprefix("hw-switch-"), "to_key": to_key,
                          "_plan": {"provider": "prov", "quota": "q", "quota_key": "q",
                                    "resolved_model_id": model_id}})


def test_turn_signature_decides_from_turn_not_send_moment(tmp_path):
    import hw_switch

    driver = hw_switch.Driver(None, tmp_path, "", "old")
    driver._event(_msg("message_start"))  # ход 1 начался на старой модели
    _queue_switch(driver)
    driver._response({"id": "hw-switch-1", "success": True})  # подтверждение до конца хода 1
    driver._event(_msg("message_end", model="old-model"))  # ход 1 честно дошёл на старой
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end", model="new-model"))  # ход 2 пошёл на новой
    record = driver.switches[0]
    assert [t["model"] for t in driver.turns] == ["old-model", "new-model"]
    assert record["from_turn"] == 2 and record["state"] == "подтверждена"
    assert driver.final_key() == "new"


def test_message_start_beyond_the_read_block_boundary(tmp_path):
    """message_start за границей блока 65536 от конца прочитанного: итог тот же, граница не решает."""
    import hw_switch

    driver = hw_switch.Driver(None, tmp_path, "", "old")
    filler = json.dumps({"type": "message_update", "message": {"role": "assistant",
                          "content": [{"type": "text", "text": "x" * 90000}]}}).encode() + b"\n"
    stream = filler + b"".join(json.dumps(e).encode() + b"\n" for e in (
        _msg("message_start"),
        {"id": "hw-switch-1", "type": "response", "success": True},  # pi отвечает уже после начала хода
        _msg("message_end", model="old-model"),
        _msg("message_start"), _msg("message_end", model="new-model")))
    driver._ingest(stream[:65536])  # команда уходит, когда начало хода ещё не прочитано
    _queue_switch(driver)
    for start in range(65536, len(stream), 65536):
        driver._ingest(stream[start:start + 65536])
    assert [t["model"] for t in driver.turns] == ["old-model", "new-model"]
    assert driver.switches[0]["from_turn"] == 2 and driver.switches[0]["state"] == "подтверждена"
    assert driver.final_key() == "new"


def test_read_chunking_does_not_change_switch_result(tmp_path):
    import hw_switch

    filler = json.dumps({"type": "message_update", "message": {"role": "assistant",
                          "content": [{"type": "text", "text": "x" * 90000}]}}).encode() + b"\n"
    stream = filler + b"".join(json.dumps(e).encode() + b"\n" for e in (
        _msg("message_start"), {"id": "hw-switch-1", "type": "response", "success": True},
        _msg("message_end", model="old-model"), _msg("message_start"),
        _msg("message_end", model="new-model")))
    results = []
    for size in (1, 7, 4096, 65536, len(stream)):
        job = tmp_path / str(size)
        job.mkdir()
        driver = hw_switch.Driver(None, job, "", "old")
        driver._ingest(stream[:65536])
        _queue_switch(driver)
        for start in range(65536, len(stream), size):
            driver._ingest(stream[start:start + size])
        record = driver.switches[0]
        results.append((driver.turns, record["state"], record["from_turn"], driver.final_key()))
    assert all(result == results[0] for result in results)
    assert results[0][1:] == ("подтверждена", 2, "new")


@pytest.mark.parametrize("model,expected", [("other", "model_mismatch"), (None, "model_unverified")])
def test_foreign_or_unsigned_turn_requires_prior_matching_response(tmp_path, model, expected):
    import hw_switch

    driver = hw_switch.Driver(None, tmp_path, "", "old")
    _queue_switch(driver)
    for event in _seq(model):
        driver._event(event)
    assert driver.switches[0]["state"] == "ожидает"
    driver._event({"type": "response", "id": "other", "success": True})
    for event in _seq(model):
        driver._event(event)
    assert driver.switches[0]["state"] == "ожидает"
    driver._event({"type": "response", "id": "hw-switch-1", "success": True})
    for event in _seq(model):
        driver._event(event)
    assert driver.switches[0]["state"] == expected


def test_no_turns_after_switch_leaves_from_turn_empty(tmp_path):
    import hw_switch

    driver = hw_switch.Driver(None, tmp_path, "", "old")
    _queue_switch(driver)
    driver._response({"id": "hw-switch-1", "success": True})
    assert driver.switches[0]["from_turn"] is None
    assert driver.switches[0]["state"] == "ожидает"
    assert driver.final_key() == "old"


# --- таблица последовательностей: состояние записи решает подпись хода, а не ответ pi ----------

PLAN = {"provider": "prov", "quota": "q", "quota_key": "q", "resolved_model_id": "new-model"}
OK_REPLY = {"id": "hw-switch-1", "type": "response", "success": True}
FAIL_REPLY = {"id": "hw-switch-1", "type": "response", "success": False, "error": "model not found"}


def _seq(*models):
    """Полные ходы с подписями: start и end на каждую модель (None = ход без подписи)."""
    events = []
    for model in models:
        events.append(_msg("message_start"))
        events.append(_msg("message_end", model=model))
    return events


def _drive(job, events):
    """Прогон Driver без процесса: запрос берётся файлом, как вживую, затем события и конец задания."""
    import hw_switch

    seen = []
    driver = hw_switch.Driver(None, job, "", "old", lambda record, records: seen.append(record),
                              lambda key: dict(PLAN))
    hw_switch.write_private_json(job / hw_switch.REQUEST, {"id": "r1", "to_key": "new", "by": "t"})
    driver._take_request()
    for event in events:
        driver._response(event) if event.get("type") == "response" else driver._event(event)
    driver._settle()
    return driver, seen, json.loads((job / hw_switch.RECORD).read_text())


@pytest.mark.parametrize("name,events,state,final,reply_ok", [
    ("ответ пришёл, ходов нет", [OK_REPLY], "model_unverified", "old", False),
    ("процесс умер между ответом и первым ходом", [OK_REPLY], "model_unverified", "old", False),
    ("ответ не пришёл, ход с целью", _seq("new-model"), "подтверждена", "new", True),
    ("ответ опоздал после хода с целью", _seq("new-model") + [OK_REPLY], "подтверждена", "new", True),
    ("цель, ход без подписи, цель", _seq("new-model", None, "new-model"), "model_unverified", "old", True),
    ("цель, чужая модель, цель", _seq("new-model", "third-model", "new-model"), "model_mismatch", "old", True),
    ("pi отклонил смену", [FAIL_REPLY], "отказ", "old", False),
])
def test_switch_state_follows_turn_signatures(tmp_path, name, events, state, final, reply_ok):
    import hw_switch

    driver, seen, record = _drive(tmp_path, events)
    assert record["state"] == state and record["count"] == 1 and record["after_turn"] == 0
    assert driver.switches[0]["state"] == state and driver.final_key() == final
    assert seen and seen[-1]["state"] == state  # наружу отдаётся то же состояние записи
    if not reply_ok:
        assert all(s["state"] != "подтверждена" for s in seen)  # новая модель не публиковалась
    reply = json.loads(hw_switch.reply_path(tmp_path, "r1").read_text())
    assert reply["ok"] is reply_ok and reply["request_id"] == "r1"
    if state == "model_unverified" and not reply_ok:
        assert "не подтверждена" in reply["reason"]


@pytest.mark.parametrize("events", [[OK_REPLY], _seq("new-model"), [FAIL_REPLY]],
                         ids=["не подтверждена", "подтверждена", "отказ pi"])
@pytest.mark.parametrize("to_key", ["other", "new"], ids=["другая модель", "текущая модель"])
def test_second_request_is_refused_with_the_exact_text(tmp_path, events, to_key):
    """Одна замена на задание без исключений: счётчик читается с диска, новый Driver автоповтора
    и повторной команды наследует запись (инварианты A, E)."""
    import hw_switch

    _drive(tmp_path, events)
    driver = hw_switch.Driver(None, tmp_path, "", "old", None, lambda key: dict(PLAN))
    hw_switch.write_private_json(tmp_path / hw_switch.REQUEST, {"id": "r2", "to_key": to_key, "by": "t"})
    driver._take_request()
    reply = json.loads(hw_switch.reply_path(tmp_path, "r2").read_text())
    assert reply["ok"] is False and reply["request_id"] == "r2"
    assert reply["reason"] == "одна замена уже была: дождись конца задания и запусти новое на следующей ступени"


def test_request_rejected_before_send_does_not_spend_the_replacement(tmp_path):
    import hw_switch

    def resolve(key):
        if key == "paid":
            raise RuntimeError("платный провайдер deepseek: только с согласия владельца")
        return dict(PLAN)

    driver = hw_switch.Driver(None, tmp_path, "", "old", None, resolve)
    for ident, to_key, word in (("same", "old", "уже идёт"), ("paid", "paid", "платный")):
        hw_switch.write_private_json(tmp_path / hw_switch.REQUEST, {"id": ident, "to_key": to_key, "by": "t"})
        driver._take_request()
        reply = json.loads(hw_switch.reply_path(tmp_path, ident).read_text())
        assert reply["ok"] is False and word in reply["reason"]
        assert not (tmp_path / hw_switch.RECORD).exists()  # отказа до отправки: счётчик не потрачен
    hw_switch.write_private_json(tmp_path / hw_switch.REQUEST, {"id": "r1", "to_key": "new", "by": "t"})
    driver._take_request()
    record = json.loads((tmp_path / hw_switch.RECORD).read_text())
    assert record["count"] == 1 and record["state"] == "ожидает"  # первая отправка тратит ровно один
    hw_switch.write_private_json(tmp_path / hw_switch.REQUEST, {"id": "r2", "to_key": "new", "by": "t"})
    driver._take_request()
    assert "одна замена уже была" in json.loads(hw_switch.reply_path(tmp_path, "r2").read_text())["reason"]


def test_turn_on_third_model_after_the_target_turn_is_mismatch(tmp_path):
    import hw_switch

    driver = hw_switch.Driver(None, tmp_path, "", "old")
    driver._event(_msg("message_start"))  # ход начался до отправки
    _queue_switch(driver)
    driver._event(_msg("message_end", model="old-model"))
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end", model="new-model"))  # ход с целью подтверждает смену
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end", model="third-model"))  # после подтверждения: чужая модель
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end", model="new-model"))  # верный ход позже не снимает отказ
    assert driver.switches[0]["state"] == "model_mismatch"
    assert driver.switches[0]["from_turn"] == 2
    assert driver.final_key() == "old"


def test_turn_without_model_after_the_target_turn_is_mismatch(tmp_path):
    import hw_switch

    driver = hw_switch.Driver(None, tmp_path, "", "old")
    _queue_switch(driver)
    driver._event({"type": "response", "id": "hw-switch-1", "success": True})
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end", model="old-model"))  # чужая подпись после ответа даёт mismatch
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end", model="new-model"))  # mismatch остаётся липким
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end"))  # ход без подписи не снимает прежнее расхождение
    assert driver.switches[0]["state"] == "model_mismatch"


def test_record_write_failure_fails_the_job(swenv, monkeypatch):
    import hw_switch
    real = hw_switch.write_private_json
    def fail_transition(path, data):
        if path.name == hw_switch.RECORD and data.get("state") != hw_switch.WAITING:
            raise OSError("disk full")
        real(path, data)
    monkeypatch.setattr(hw_switch, "write_private_json", fail_transition)
    monkeypatch.setenv("FAKE_PI_TURNS", "5")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    switch(job, "glm-5.3", "--wait", "1")
    result = live.finish()
    assert result["status"] == "failed" and result["reason"] == "model_unverified"
    assert result["model_key"] == "glm-5.3-flash"


def _switch_before_anomaly(swenv, live):
    # Hold the fake worker after turn one until it receives set_model, then
    # after turn two until the client observes confirmation. Later turns
    # deliberately break the model signature and must still fail the job.
    job = live.start()
    live.wait_turns(1)
    assert switch(job, "glm-5.3") == 0
    assert [r["turn"] for r in log_rows(swenv) if r["kind"] == "turn"] == [1, 2]
    (swenv / "release-pi").touch()
    return job, live.finish()


@pytest.mark.parametrize("anomaly,reason", [("unsigned", "model_unverified"), ("other", "model_mismatch")])
def test_unconfirmed_model_is_not_published(swenv, gated_live, monkeypatch, anomaly, reason):
    import hw_switch
    events = []
    statuses = []
    append = hw_run.hw_events.append_event
    write = hw_run.write_json
    def capture_event(event):
        events.append(dict(event))
        return append(event)
    def capture_status(path, data):
        if Path(path).name == "status.json" and data.get("switches"):
            statuses.append(dict(data))
        return write(path, data)
    monkeypatch.setattr(hw_run.hw_events, "append_event", capture_event)
    monkeypatch.setattr(hw_run, "write_json", capture_status)
    monkeypatch.setenv("FAKE_PI_TURNS", "5")
    monkeypatch.setenv("FAKE_PI_ANOMALY", anomaly)
    job, result = _switch_before_anomaly(swenv, gated_live)
    assert result["model_key"] == "glm-5.3-flash"
    assert hw_switch.confirmed_key(job) is None
    assert any(s["switches"][0]["state"] == reason and s["model_key"] == "glm-5.3-flash" for s in statuses)
    assert any(e.get("reason") == "model_switch" and e.get("switch_state") == reason
               and e["model_key"] == "glm-5.3-flash" for e in events)


@pytest.mark.parametrize("anomaly,reason", [("unsigned", "model_unverified"), ("other", "model_mismatch")])
def test_anomalous_turn_after_confirmation_stays_failed(swenv, gated_live, monkeypatch, anomaly, reason):
    monkeypatch.setenv("FAKE_PI_TURNS", "5")
    monkeypatch.setenv("FAKE_PI_ANOMALY", anomaly)
    _, result = _switch_before_anomaly(swenv, gated_live)
    assert result["model_switches"][0]["state"] == reason
    assert result["status"] == "failed" and result["reason"] == reason


@pytest.mark.parametrize("unsigned,expected", [(True, "model_unverified"), (False, None)])
def test_unsigned_before_confirmation_job_category(swenv, gated_live, monkeypatch, unsigned, expected):
    monkeypatch.setenv("FAKE_PI_TURNS", "5")
    if unsigned:
        monkeypatch.setenv("FAKE_PI_UNSIGNED_FIRST_SWITCH", "1")
    job = gated_live.start()
    gated_live.wait_turns(1)
    switch(job, "glm-5.3", "--wait", "1")
    gated_live.wait_turns(2)
    assert [(r["kind"], r["model"]) for r in log_rows(swenv)] == [
        ("turn", "glm-5.3-flash"), ("set_model", "glm-5.3"), ("turn", "glm-5.3"),
    ]
    (swenv / "release-pi").touch()
    result = gated_live.finish()
    if unsigned:
        assert result["model_switches"][0]["state"] == "model_unverified"
        assert result["model_key"] == "glm-5.3-flash"
        assert result["status"] == "failed" and result["reason"] == expected
    else:
        assert result["status"] == "ok" and result["model_key"] == "glm-5.3"


def test_unsigned_turn_after_confirmation_fails_the_job(swenv, gated_live, monkeypatch):
    monkeypatch.setenv("FAKE_PI_TURNS", "5")
    monkeypatch.setenv("FAKE_PI_UNSIGNED_AFTER", "3")  # ход 3 подписан целью, дальше без подписи
    _, result = _switch_before_anomaly(swenv, gated_live)
    assert result["status"] == "failed" and result["reason"] == "model_unverified"
    assert [s["to"] for s in result["model_switches"]] == ["glm-5.3"]
    assert result["model_switches"][0]["state"] == "model_unverified"


def test_torn_json_lines_do_not_kill_the_stream(tmp_path):
    import hw_switch

    driver = hw_switch.Driver(None, tmp_path, "", "old")
    good = json.dumps(_msg("message_end", model="old-model")).encode()
    start = json.dumps(_msg("message_start")).encode()
    driver._ingest(b'{"type": "message_end", "message"' + good[:7] + b"\n")  # оборванный JSON
    driver._ingest(b"not a json line at all\n")  # мусор без фигурной скобки игнорируется
    driver._ingest(start[:20])  # обрыв посреди строки без перевода строки
    driver._ingest(start[20:] + b"\n" + good + b"\n")  # хвост доносит строку целиком
    assert [t["model"] for t in driver.turns] == ["old-model"]
    assert driver.turns[0]["start"] > 0


def test_late_failure_reply_does_not_override_the_turn_confirmation(tmp_path):
    import hw_switch

    seen = []
    driver = hw_switch.Driver(None, tmp_path, "", "initial", lambda record, records: seen.append(record["state"]))
    _queue_switch(driver)
    driver._event(_msg("message_start"))
    driver._event(_msg("message_end", model="new-model"))  # ход с целью подтвердил смену
    driver._response({"id": "hw-switch-1", "success": False, "error": "поздний отказ pi"})
    assert driver.switches[0]["state"] == "подтверждена"  # опоздавший ответ ничего не перебил
    assert driver.key == "new" and driver.final_key() == "new"
    assert seen[-1] == "подтверждена"  # статус задания получает действующую модель, а не отказ


def test_two_creations_do_not_overwrite_each_other(tmp_path):
    import hw_switch

    path = tmp_path / "req.json"
    hw_switch.create_private_json(path, {"id": "a"})
    with pytest.raises(FileExistsError):
        hw_switch.create_private_json(path, {"id": "b"})
    assert json.loads(path.read_text())["id"] == "a" and not list(tmp_path.glob("*.tmp"))


def test_late_set_model_answer_is_still_counted(swenv, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_PI_TURNS", "5")
    monkeypatch.setenv("FAKE_PI_SETMODEL_DELAY", "0.6")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    assert switch(job, "glm-5.3", "--wait", "0.15") != 0  # ответа pi всё ещё нет: команда сдалась
    assert "ожидает подтверждения ходом" in capsys.readouterr().out
    result = live.finish()
    assert result["status"] == "ok" and result["answer"] == "turn5:glm-5.3"
    assert result["model_key"] == "glm-5.3"  # ход с целью подтвердил смену без ответа pi
    assert [s["to"] for s in result["model_switches"]] == ["glm-5.3"]
    assert result["model_switches"][0]["state"] == "подтверждена"
    assert json.loads((job / "status.json").read_text())["switches"][0]["to"] == "glm-5.3"


def test_switch_during_last_turn_keeps_the_model_that_ended_the_answer(swenv, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_PI_TURNS", "2")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    assert switch(job, "glm-5.3", "--wait", "2") != 0
    assert "ожидает подтверждения ходом" in capsys.readouterr().out
    mid = json.loads((job / "status.json").read_text())  # статус до конца: прежняя модель, пометка ожидания
    assert mid["model_key"] == "glm-5.3-flash" and mid["switches"][0]["state"] == "ожидает"
    result = live.finish()
    assert result["status"] == "ok", result.get("reason")
    assert result["answer"] == "turn2:glm-5.3-flash" and result["model_key"] == "glm-5.3-flash"
    assert [s["to"] for s in result["model_switches"]] == ["glm-5.3"]
    assert result["model_switches"][0]["state"] == "model_unverified"


def test_limit_after_provider_change_is_recorded_on_the_new_provider(swenv, monkeypatch, gated_live):
    (swenv / "roster.yaml").write_text((swenv / "roster.yaml").read_text().replace(
        "  - id: opus\n", "  - id: other-pi\n    can: [worker, reviewer]\n    hw_run:\n      cli: pi\n      provider: prov2\n"
        "      quota: grok\n      default_model: other-m\n      models:\n        other-m:\n"
        "          efforts: {}\n  - id: opus\n"), encoding="utf-8")
    with open(swenv / "models.yaml", "a", encoding="utf-8") as handle:
        handle.write("  other-m:\n    runtimes: [pi]\n")
    seen = []
    monkeypatch.setattr(hw_run.live_limits, "mark_result", lambda verdict, agent, quota, *a, **k: seen.append(quota) or False)
    monkeypatch.setenv("FAKE_PI_TURNS", "3")
    monkeypatch.setenv("FAKE_PI_ERROR", "429")
    live = gated_live
    job = live.start()
    live.wait_turns(1)
    assert switch(job, "other-m") == 0
    (swenv / "release-pi").touch()
    result = live.finish()
    assert result["status"] == "failed" and result["reason"] == "limit"
    assert seen == ["grok"]


def test_timed_out_switch_still_counts_as_the_used_replacement(swenv, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_PI_TURNS", "8")
    monkeypatch.setenv("FAKE_PI_SETMODEL_DELAY", "1.5")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    assert switch(job, "glm-5.3", "--wait", "2") == 0  # ход с целью подтверждает смену, ответ pi опоздал
    capsys.readouterr()
    assert switch(job, "glm-5.3", "--wait", "1") != 0  # замена уже израсходована
    assert "одна замена уже была: дождись конца задания и запусти новое на следующей ступени" in capsys.readouterr().out
    result = live.finish()
    assert len([r for r in log_rows(swenv) if r["kind"] == "set_model"]) == 1
    assert [s["to"] for s in result["model_switches"]] == ["glm-5.3"]
    assert result["model_switches"][0]["state"] == "подтверждена"


@pytest.mark.parametrize("anomaly", [None, "unsigned", "other"])
def test_auto_retry_inherits_the_switch_and_runs_on_the_new_model(swenv, monkeypatch, capsys, anomaly):
    """Автоповтор после premature_finish: новый Driver в той же папке наследует запись о смене —
    повтор идёт на подтверждённой модели, вторая замена отклонена точным текстом (инварианты A, E)."""
    repo = swenv / "repo"
    repo.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "t@example.test"), ("config", "user.name", "t")):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True, capture_output=True)
    monkeypatch.setenv("FAKE_PI_TURNS", "3")
    monkeypatch.setenv("FAKE_PI_DELAY", "0.8")
    monkeypatch.setenv("FAKE_PI_PREMATURE_FIRST", "1")
    monkeypatch.setenv("FAKE_PI_FIRST_MARKER", str(swenv / "first.attempt"))
    if anomaly:
        monkeypatch.setenv("FAKE_PI_RETRY_ANOMALY", anomaly)
    events = []
    append = hw_run.hw_events.append_event
    def capture(event):
        events.append(dict(event))
        return append(event)
    monkeypatch.setattr(hw_run.hw_events, "append_event", capture)
    box = {}

    def run():
        box["r"] = hw_run.run_task("glm-pi", "сделай", task_mode="implementation", workdir=repo,
                                   timeout_s=90, start_timeout_s=10)

    runner = threading.Thread(target=run, daemon=True)
    runner.start()
    deadline = time.time() + 10
    while time.time() < deadline:
        jobs = list(hw_run.jobs_root().glob("job-*")) if hw_run.jobs_root().exists() else []
        if jobs and (jobs[0] / "status.json").exists():
            break
        time.sleep(0.05)
    else:
        raise AssertionError("задание не началось")
    job = jobs[0]
    deadline = time.time() + 15
    while time.time() < deadline:
        if sum(r.get("kind") == "turn" for r in log_rows(swenv)) >= 1:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("ходы не идут")
    assert switch(job, "glm-5.3") == 0  # смена подтверждена ходом в попытке 1
    deadline = time.time() + 20
    while time.time() < deadline:
        if len({r["pid"] for r in log_rows(swenv)}) >= 2:
            break  # попытка 1 кончилась пустым отказом, автоповтор стартовал
        time.sleep(0.05)
    else:
        raise AssertionError("автоповтор не начался")
    capsys.readouterr()
    assert switch(job, "glm-5.3-flash") != 0
    assert "одна замена уже была: дождись конца задания и запусти новое на следующей ступени" in capsys.readouterr().out
    runner.join(60)
    result = box.get("r")
    assert result is not None
    assert result["status"] == ("failed" if anomaly else "ok"), result.get("reason")
    assert result["attempts"] and result["attempts"][0]["reason"] == "premature_finish"
    assert (job / "attempt-1" / "retry_prompt.md").exists()
    expected = "glm-5.3-flash" if anomaly else "glm-5.3"
    assert result["model_key"] == expected and result["switched_from"] == "glm-5.3-flash"
    assert json.loads((job / "result.json").read_text())["model_key"] == expected
    assert json.loads((job / "status.json").read_text())["model_key"] == expected
    assert [e for e in events if e.get("job_id") == job.name and e.get("reason") != "model_switch"][-1]["model_key"] == expected
    pids = {r["pid"] for r in log_rows(swenv)}
    retry_turns = [r for r in log_rows(swenv) if r["kind"] == "turn" and r["pid"] == max(pids)]
    assert retry_turns and {r["model"] for r in retry_turns} == {"glm-5.3"}  # повтор идёт на цели


def test_timeout_never_deletes_a_request_that_replaced_its_own(swenv, monkeypatch):
    """Исполнитель взял первый запрос, другая команда положила следующий, пока первая смотрит id."""
    import hw_switch

    job = craft_job("job-window")
    real = hw_run.read_json

    def spy(path, *a, **k):
        if Path(path).name.startswith("switch.reply.") and not done:
            done.append(real(job / hw_switch.REQUEST)["id"])
            (job / hw_switch.REQUEST).unlink()  # исполнитель взял первый запрос
            hw_switch.create_private_json(job / hw_switch.REQUEST, {"id": "next", "to_key": "glm-5.3", "by": "y"})
        if Path(path).name == hw_switch.REQUEST:  # старая схема сверяла id тут и потом удаляла
            return {"id": done[0]}  # сверка прошла до подмены, удаление идёт после
        return real(path, *a, **k)
    done = []
    monkeypatch.setattr(hw_run, "read_json", spy)
    assert switch(job, "glm-5.3", "--wait", "0.3") != 0
    assert json.loads((job / hw_switch.REQUEST).read_text())["id"] == "next"


def test_runner_drops_an_expired_request(swenv, monkeypatch):
    import hw_switch

    monkeypatch.setenv("FAKE_PI_TURNS", "4")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    hw_switch.write_private_json(job / hw_switch.REQUEST, {
        "id": "old", "to_key": "glm-5.3", "by": "x", "expires_at": time.time() - 5})
    assert wait_for(lambda: not (job / hw_switch.REQUEST).exists())
    result = live.finish()
    assert result["status"] == "ok" and "model_switches" not in result
    assert not [r for r in log_rows(swenv) if r["kind"] == "set_model"]


def test_confirmation_delayed_past_the_next_turn_keeps_the_real_turn(swenv, monkeypatch):
    monkeypatch.setenv("FAKE_PI_TURNS", "7")
    monkeypatch.setenv("FAKE_PI_SETMODEL_DELAY", "1.0")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    assert switch(job, "glm-5.3", "--wait", "5") == 0
    result = live.finish()
    turns = [r for r in log_rows(swenv) if r["kind"] == "turn"]
    first_new = next(r["turn"] for r in turns if r["model"] == "glm-5.3")
    assert result["status"] == "ok", result.get("reason")
    assert result["model_switches"][0]["from_turn"] == first_new
    assert result["model_key"] == "glm-5.3"


def test_confirmation_after_settled_still_lands_in_history(swenv, monkeypatch, gated_live):
    monkeypatch.setenv("FAKE_PI_TURNS", "3")
    monkeypatch.setenv("FAKE_PI_SETMODEL_DELAY", "2.0")  # подтверждение придёт после agent_settled
    live = gated_live
    job = live.start()
    live.wait_turns(1)
    assert switch(job, "glm-5.3") == 0
    (swenv / "release-pi").touch()
    result = live.finish()
    assert result["status"] == "ok", result.get("reason")
    assert result["answer"] == "turn3:glm-5.3" and result["model_key"] == "glm-5.3"
    assert [s["to"] for s in result["model_switches"]] == ["glm-5.3"]
    assert not any(s.get("unconfirmed") for s in result["model_switches"])


def test_silent_pi_answer_is_replaced_by_the_turn_signature(swenv, monkeypatch, gated_live):
    """Ответа pi нет совсем, но ходы подписаны целью: смена подтверждена подписью (инварианты B, C)."""
    monkeypatch.setenv("FAKE_PI_TURNS", "3")
    monkeypatch.setenv("FAKE_PI_SETMODEL_SILENT", "1")
    live = gated_live
    job = live.start()
    live.wait_turns(1)
    assert switch(job, "glm-5.3") == 0  # команда ждёт ход с целью, а не ответ pi
    (swenv / "release-pi").touch()
    started = time.monotonic()
    result = live.finish()
    assert time.monotonic() - started < 20
    assert result["status"] == "ok", result.get("reason")
    assert result["answer"] == "turn3:glm-5.3" and result["model_key"] == "glm-5.3"
    saved = result["model_switches"]
    assert len(saved) == 1 and saved[0]["to"] == "glm-5.3" and saved[0]["state"] == "подтверждена"
    assert "model_switch_unverified" not in result
    assert not any("не подтверждена" in note for note in result.get("notes", []))


class _FakeProc:
    """Процесс для ручного прогона потока чтения: stdin это труба, статус управляется руками."""

    def __init__(self):
        read_fd, write_fd = os.pipe()
        self.read_fd = read_fd  # держим открытым: EPIPE означал бы смерть pi
        os.set_blocking(write_fd, False)
        self.stdin = os.fdopen(write_fd, "wb")
        self.rc = None

    def poll(self):
        return self.rc


def test_finish_drains_a_finite_tail_and_joins(tmp_path):
    import hw_switch

    job = tmp_path / "job"
    job.mkdir()
    out = job / "stdout.txt"
    out.write_bytes(json.dumps({"id": "hw-switch-1", "type": "response", "success": True}).encode() + b"\n")
    proc = _FakeProc()
    driver = hw_switch.Driver(proc, job, "", "old")
    _queue_switch(driver)
    driver.start()
    for _ in range(5):  # медленный, но конечный хвост
        with open(out, "ab") as handle:
            handle.write(json.dumps(_msg("message_start")).encode() + b"\n")
            handle.write(json.dumps(_msg("message_end", model="new-model")).encode() + b"\n")
        time.sleep(0.01)
    proc.rc = 0
    result = driver.finish(5)
    assert result["incomplete"] is False
    assert result["switches"][0]["from_turn"] == 1 and len(driver.turns) == 5
    assert result["final_key"] == "new" and driver.final_key() == "new"


def test_unreadable_stdout_ends_the_reader_without_a_crash(tmp_path, monkeypatch):
    import hw_switch

    job = tmp_path / "job"
    job.mkdir()
    (job / "stdout.txt").mkdir()  # не читается как файл: крайний случай закрытого stdout
    seen = []
    monkeypatch.setattr(threading, "excepthook", lambda arg: seen.append(arg))
    proc = _FakeProc()
    driver = hw_switch.Driver(proc, job, "", "old")
    driver.start()
    result = driver.finish(5)
    assert result["incomplete"] is False and result["switches"] == []
    assert result["final_key"] == "old"
    assert seen == []  # поток кончился сам, без необработанного исключения


def test_finish_with_a_huge_slow_tail_is_an_incomplete_refusal_with_a_frozen_snapshot(tmp_path):
    import hw_switch

    job = tmp_path / "job"
    job.mkdir()
    out = job / "stdout.txt"
    out.write_bytes(json.dumps({"id": "hw-switch-1", "type": "response", "success": True}).encode() + b"\n")
    proc = _FakeProc()
    driver = hw_switch.Driver(proc, job, "", "old")
    _queue_switch(driver)
    driver.start()
    time.sleep(0.2)  # подтверждение смены уже прочитано потоком
    blob = (b'{"type":"message_update","message":{"role":"assistant","content":'
            b'[{"type":"text","text":"' + b"x" * 20_000_000 + b'"}]}}\n')
    with open(out, "ab") as handle:
        handle.write(blob)  # большой медленный хвост: разбор занимает больше срока finish
    result = driver.finish(0.05)
    assert result["incomplete"] is True  # поток не завершился за срок: итогу верить нельзя
    frozen = [dict(r) for r in result["switches"]]  # снимок: с ним сверяем отданное позже
    assert result["final_key"] == "old"  # ключ из того же снимка, не из живого состояния
    assert frozen[0]["from_turn"] is None
    with open(out, "ab") as handle:  # хвост доносит ход на новой модели уже после возврата
        handle.write(json.dumps(_msg("message_start")).encode() + b"\n")
        handle.write(json.dumps(_msg("message_end", model="new-model")).encode() + b"\n")
    driver.join(10)
    assert result["switches"] == frozen and result["final_key"] == "old"  # снимок не меняется
    assert driver.switches[0]["from_turn"] == 1  # живая история тем временем доросла
    assert driver.final_key() == "new"


def test_unfinished_reader_thread_fails_the_job(swenv, monkeypatch, gated_live):
    import hw_switch

    real = hw_switch.Driver.finish

    def stuck(self, wait_s=3.0):
        return {**real(self, wait_s), "incomplete": True}  # поток чтения пережил срок дочитки

    monkeypatch.setattr(hw_switch.Driver, "finish", stuck)
    monkeypatch.setenv("FAKE_PI_TURNS", "3")
    live = gated_live
    job = live.start()
    live.wait_turns(1)
    assert switch(job, "glm-5.3") == 0
    (swenv / "release-pi").touch()
    result = live.finish()
    assert result["status"] == "failed" and result["reason"] == "model_unverified"
    assert result.get("model_switch_incomplete") is True
    assert any("дочитан не до конца" in note for note in result.get("notes", []))


def test_turn_started_before_confirmation_keeps_previous_model(tmp_path):
    import hw_switch

    driver = hw_switch.Driver(None, tmp_path, "", "initial")
    driver._event(_msg("message_start"))  # ход 1 начался на старой
    _queue_switch(driver, to_key="new", model_id="new-model")
    driver._response({"id": "hw-switch-1", "success": True})  # подтверждение пришло после начала хода
    driver._event(_msg("message_end", model="initial-model"))  # ход 1 оказался последним
    assert [t["model"] for t in driver.turns] == ["initial-model"]
    assert driver.switches[0]["from_turn"] is None and driver.switches[0]["state"] == "ожидает"
    assert driver.final_key() == "initial"


def test_deeply_nested_request_is_refused_and_the_job_lives(swenv, monkeypatch):
    import hw_switch

    monkeypatch.setenv("FAKE_PI_TURNS", "4")
    live = Live(swenv)
    job = live.start()
    live.wait_turns(1)
    path = job / hw_switch.REQUEST
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write('{"to_key": ' + "[" * 30000 + "]" * 30000 + "}")
    assert wait_for(lambda: (job / hw_switch.REPLY).exists())
    assert json.loads((job / hw_switch.REPLY).read_text())["ok"] is False
    result = live.finish()
    assert result["status"] == "ok" and result["answer"] == "turn4:glm-5.3-flash"
    assert "model_switches" not in result


# --- автопродолжение незаконченного исполнителя (владелец 10.12) -------------------------------

CONTINUE_TEXT = ("Продолжай ту же задачу с того места, где остановился: сделай оставшееся. "
                 "Не перепроверяй уже сделанное. Закончи, только когда всё сделано или упёрся "
                 "в настоящий блокер (назови его).")


@pytest.mark.parametrize("text,expected", [
    ("HW-INCOMPLETE: шаг 2 не реализован", True),
    ("  **HW-INCOMPLETE:** осталась сборка", True),
    ("Сводка\n\nHW-INCOMPLETE: не в первой строке", False),  # маркер решает только первая строка
    ("Шаг 2 не реализован, продолжение требует отдельного прохода", True),
    ("Задача не завершена: тесты красные", True),
    ("Задача не завершён вовсе", True),
    ("отчёт: not implemented", True),
    ("not finished: половина", True),
    ("remaining work: правки схемы", True),
    ("Всё сделано: код, тесты и документация.", False),
    ("", False),
    (None, False),
    (123, False),
])
def test_incomplete_report_marker_and_phrases(text, expected):
    import hw_switch
    assert hw_switch.incomplete_report(text) is expected


def _feed_run(out: Path, text: str, model="old-model", stop="stop", aborted=None) -> None:
    """Прогон исполнителя в stdout.txt: ход с финальным текстом и успокоение агента."""
    message = {"role": "assistant", "model": model, "stopReason": stop,
               "content": [{"type": "text", "text": text}]}
    settled = {"type": "agent_settled"}
    if aborted is not None:
        settled["aborted"] = aborted
    for event in ({"type": "message_start", "message": {"role": "assistant"}},
                  {"type": "message_end", "message": message}, settled):
        with open(out, "ab") as handle:
            handle.write(json.dumps(event, ensure_ascii=False).encode() + b"\n")


def _read_prompt(proc, seconds=10.0):
    """Команда prompt из stdin поддельного процесса: сначала исходная, потом автопродолжения.
    None — за срок ничего не пришло (продолжения нет)."""
    os.set_blocking(proc.read_fd, False)
    deadline = time.time() + seconds
    buf = b""
    while time.time() < deadline:
        try:
            buf += os.read(proc.read_fd, 65536)
        except BlockingIOError:
            pass
        *lines, buf = buf.split(b"\n")
        for raw in lines:
            raw = raw.strip()
            if raw.startswith(b"{"):
                cmd = json.loads(raw)
                if cmd.get("type") == "prompt":
                    return cmd
        time.sleep(0.01)
    return None


def _driver(tmp_path, task_mode="implementation", *, exited_tail=None, **kwargs):
    import hw_switch
    job = tmp_path / "job"
    job.mkdir()
    out = job / "stdout.txt"
    out.write_bytes(b"")
    proc = _FakeProc()
    if exited_tail is not None:
        # A dead writer has a finite, pre-existing tail. Publish both before
        # starting the reader so it cannot observe death before the last byte.
        _feed_run(out, exited_tail)
        proc.rc = 0
    driver = hw_switch.Driver(proc, job, "сделай всё", "old", task_mode=task_mode, **kwargs)
    driver.start()
    assert _read_prompt(proc)["message"] == "сделай всё"  # исходный промпт ушёл тем же путём
    return driver, proc, out


def test_auto_continue_sent_once_on_hw_incomplete(tmp_path):
    import hw_switch
    driver, proc, out = _driver(tmp_path)
    _feed_run(out, "HW-INCOMPLETE: шаг 2 не реализован")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT  # продолжение в том же stdin-сеансе
    _feed_run(out, "Всё сделано: код и тесты.")
    proc.rc = 0  # задание кончилось: как живой pi, процесс больше не держит дочитку
    result = driver.finish(10)
    assert result["auto_continues"] == 1 and result["incomplete_reported"] is False
    assert result["incomplete"] is False and result["switches"] == []
    assert driver.auto_continues == 1


def test_auto_continue_on_phrase_report_without_marker(tmp_path):
    import hw_switch
    driver, proc, out = _driver(tmp_path)
    _feed_run(out, "Задача не завершена: осталась миграция")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    _feed_run(out, "Готово.")
    proc.rc = 0
    assert driver.finish(10)["auto_continues"] == 1


def test_no_auto_continue_for_clean_final_answer(tmp_path):
    import hw_switch
    driver, proc, out = _driver(tmp_path)
    _feed_run(out, "Всё сделано, тесты зелёные.")
    assert _read_prompt(proc, 1.0) is None  # чистому финалу продолжение не положено
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 0 and result["incomplete_reported"] is False


def test_no_auto_continue_in_review_mode(tmp_path):
    import hw_switch
    driver, proc, out = _driver(tmp_path, task_mode="review")
    _feed_run(out, "HW-INCOMPLETE: шаг 2 не реализован")
    assert _read_prompt(proc, 1.0) is None  # ревью не продолжается автоматически
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 0 and result["incomplete_reported"] is False


def test_auto_continue_stops_after_limit_and_marks_result(tmp_path):
    import hw_switch
    driver, proc, out = _driver(tmp_path)
    for _ in range(hw_switch.MAX_AUTO_CONTINUE):
        _feed_run(out, "HW-INCOMPLETE: остался последний шаг")
        assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    _feed_run(out, "HW-INCOMPLETE: всё ещё не всё")  # предел исчерпан: продолжения больше нет
    assert _read_prompt(proc, 1.0) is None
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == hw_switch.MAX_AUTO_CONTINUE
    assert result["incomplete_reported"] is True


@pytest.mark.parametrize("feed", ["aborted", "error_stop", "dead_proc", "closed_stdin"])
def test_no_auto_continue_on_aborted_failed_or_dead_run(tmp_path, feed):
    import hw_switch
    tail = "HW-INCOMPLETE: остался шаг" if feed == "dead_proc" else None
    driver, proc, out = _driver(tmp_path, exited_tail=tail)
    if feed == "aborted":
        _feed_run(out, "HW-INCOMPLETE: остался шаг", aborted=True)
    elif feed == "error_stop":
        _feed_run(out, "HW-INCOMPLETE: остался шаг", stop="error")
    elif feed == "closed_stdin":
        proc.stdin.close()  # stdin уже закрыт: отправить продолжение некуда
        _feed_run(out, "HW-INCOMPLETE: остался шаг")
    assert _read_prompt(proc, 1.0) is None
    proc.rc = 0
    result = driver.finish(10)
    # продолжения нет; пометка — по последнему нормально законченному ходу (круги 4 и 8):
    # ход с ошибкой отчётом не считается, остальные пути кончаются отчётом HW-INCOMPLETE
    assert result["auto_continues"] == 0
    assert result["incomplete_reported"] is (feed != "error_stop")


def test_no_auto_continue_while_model_switch_is_pending(tmp_path):
    import hw_switch
    driver, proc, out = _driver(tmp_path)
    _queue_switch(driver)  # смена отправлена и ждёт ход с целью: она важнее продолжения
    _feed_run(out, "HW-INCOMPLETE: остался шаг", model="old-model")
    assert _read_prompt(proc, 1.0) is None
    _feed_run(out, "", model="new-model")  # ход с целью подтверждает смену, задание кончается
    proc.rc = 0
    result = driver.finish(10)
    # пустой ход отчёт не затирает: последний отчёт — о незаконченной задаче (круг 5)
    assert result["auto_continues"] == 0 and result["incomplete_reported"] is True
    assert result["switches"][0]["state"] == hw_switch.CONFIRMED


def _impl_run(swenv, monkeypatch, *, final_texts, turns="2"):
    monkeypatch.setenv("FAKE_PI_TURNS", turns)
    monkeypatch.setenv("FAKE_PI_DELAY", "0.05")
    monkeypatch.setenv("FAKE_PI_FINAL_TEXTS", json.dumps(final_texts, ensure_ascii=False))
    workdir = swenv / "repo"
    workdir.mkdir(exist_ok=True)
    return hw_run.run_task("glm-pi", "сделай всё и закончи", task_mode="implementation",
                           workdir=workdir, timeout_s=90, start_timeout_s=10, post_check=False)


def test_auto_continue_same_session_and_fields_recorded(swenv, monkeypatch):
    """HW-INCOMPLETE в rpc-сеансе pi: продолжение в том же процессе (без перезапуска),
    финал чистый; счётчик в result.json и status.json, событие auto_continue в журнале."""
    result = _impl_run(swenv, monkeypatch, final_texts=["HW-INCOMPLETE: шаг 2 не реализован"])
    assert result["status"] == "ok", result.get("reason")
    assert result["answer"] == "turn2:glm-5.3-flash"  # продолженный прогон закончил чисто
    assert result["auto_continues"] == 1 and "incomplete_reported" not in result
    job = Path(result["job_dir"])
    assert json.loads((job / "result.json").read_text())["auto_continues"] == 1
    assert json.loads((job / "status.json").read_text())["auto_continues"] == 1
    assert len({r["pid"] for r in log_rows(swenv)}) == 1  # один процесс на оба прогона
    assert sum(r.get("kind") == "turn" for r in log_rows(swenv)) == 4  # два прогона по два хода
    events = (Path(os.environ["XDG_STATE_HOME"]) / "hw-run").rglob("*")
    assert any("auto_continue" in p.read_text() for p in events
               if p.is_file() and p.suffix in (".jsonl", ".json", ".log"))


def test_auto_continue_limit_keeps_status_but_marks_incomplete(swenv, monkeypatch):
    """Два продолжения исчерпаны, исполнитель всё ещё сообщает о незаконченности: статус и rc
    не меняются, но итог несёт incomplete_reported, чтобы оркестратор не читал его как чистый успех."""
    result = _impl_run(swenv, monkeypatch, final_texts=["HW-INCOMPLETE: шаг 1"] * 3, turns="1")
    assert result["status"] == "ok" and result["rc"] == 0
    assert result["auto_continues"] == 2 and result["incomplete_reported"] is True
    assert result["answer"] == "HW-INCOMPLETE: шаг 1"
    assert sum(r.get("kind") == "turn" for r in log_rows(swenv)) == 3  # три прогона по ходу


def test_review_job_with_incomplete_report_is_not_continued(swenv, monkeypatch):
    monkeypatch.setenv("FAKE_PI_TURNS", "1")
    monkeypatch.setenv("FAKE_PI_DELAY", "0.05")
    monkeypatch.setenv("FAKE_PI_FINAL_TEXTS", json.dumps(["HW-INCOMPLETE: шаг 2"], ensure_ascii=False))
    result = hw_run.run_task("glm-pi", "разбери код", timeout_s=60, start_timeout_s=10)
    assert result["status"] == "ok"
    assert result["answer"] == "HW-INCOMPLETE: шаг 2"
    assert "auto_continues" not in result and "incomplete_reported" not in result
    assert sum(r.get("kind") == "turn" for r in log_rows(swenv)) == 1  # один прогон, без продолжений


def test_a_finished_report_mentioning_an_out_of_scope_gap_deep_down_is_not_continued():
    """Фраза самоотчёта засчитывается только в начале отчёта (итог): готовый отчёт, где ниже
    сказано «X не реализован — вне задачи», продолжения не получает; итог «Шаг 2 не реализован»
    в первой строке — получает."""
    import hw_switch
    done = "Готово: все шесть частей сделаны и закоммичены.\n" + "Подробности. " * 40 + \
        "Экспорт в CSV не реализован — вне задачи."
    assert hw_switch.incomplete_report(done) is False
    assert hw_switch.incomplete_report("**Шаг 2 не реализован.** Успел проверить исходное состояние.") is True


def test_self_stop_phrasings_from_the_job_archive_are_continued():
    """Формулировки самоостановки terra-pi из архива заданий (сверка 10.12) получают
    продолжение; готовые отчёты glm-pi — нет."""
    import hw_switch
    stopped = [
        "**Задача выполнена частично; коммита нет.** Исправлена классификация.",  # 192019-254640
        "**Выполнен только срез `hw-board handoff`.** Передача обновляет владельца.",  # 194003-50e736
        "**Пункт A выполнен частично**, коммит `e3cadc8a`.",  # 085815-f5d1a6
        "**D3c не выполнено:** тесты не переведены на сегменты, коммит не создан.",  # 102557-f8a1a8
        "**Прототип не готов:** код не создан, на стенд ничего не установлено.",  # 124706-d59d87
        "**Работа остановлена без изменений и коммитов.**",  # 143841-2ddc94
        "**Коммит не создан:** реализация осталась в рабочем дереве.",  # 194307-aa740f
    ]
    for text in stopped:
        assert hw_switch.incomplete_report(text) is True, text
    done = [
        "Готово. Коммит `00000001` на `stats/ladder`, рабочее дерево чистое.",
        "Готово: все части сделаны, тесты зелёные, коммит `abc1234`.",
        "Готово. Миграцию не готовил: она уже была в ветке, коммит `abc1234`.",
    ]
    for text in done:
        assert hw_switch.incomplete_report(text) is False, text


def test_a_named_blocker_or_env_problem_is_not_continued():
    """Внешний блокер (слот, 401, нет sass) продолжением не снимается: отчёт с «Блокер:» в
    первой строке или со строкой ENV_PROBLEM не продолжается даже с фразой незаконченности
    или маркером. Слово «блокеры» внутри фразы о своей недоделке — продолжается."""
    import hw_switch
    assert hw_switch.incomplete_report(
        "Блокер: `hw-permit run --kind tests` — слот не освободился.\nЗадача не завершена.") is False
    assert hw_switch.incomplete_report(
        "**Blocker:** 401 Unauthorized.\nnot finished") is False
    assert hw_switch.incomplete_report(
        "HW-INCOMPLETE: нужен sass\n- ENV_PROBLEM: sass unavailable") is False
    assert hw_switch.incomplete_report(
        "**Шаг 6 не завершён.** Исправлен только первый пункт, остальные блокеры остаются.") is True


def test_no_auto_continue_once_the_job_is_cancelled_or_out_of_time(tmp_path):
    """Отмену и срок надзор фиксирует раньше, чем драйвер видит смерть процесса: отказ
    may_continue перед отправкой — продолжения нет (ревью sol-pi 10.12, находка 1)."""
    driver, proc, out = _driver(tmp_path, may_continue=lambda send: None)  # проверка не отправила
    _feed_run(out, "HW-INCOMPLETE: остался шаг")
    assert _read_prompt(proc, 1.0) is None
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 0


def test_a_failing_may_continue_check_means_no_continue(tmp_path):
    def broken(send):
        raise OSError("status.json недоступен")
    driver, proc, out = _driver(tmp_path, may_continue=broken)
    _feed_run(out, "HW-INCOMPLETE: остался шаг")
    assert _read_prompt(proc, 1.0) is None
    proc.rc = 0
    assert driver.finish(10)["auto_continues"] == 0


def test_a_refused_continue_keeps_the_incomplete_mark(tmp_path):
    """pi перехватил или отклонил продолжение (disposition=handled / success=false): итог не
    чистый успех, incomplete_reported=True (находка 2)."""
    import hw_switch
    for n, response in enumerate(({"success": True, "data": {"disposition": "handled"}},
                                  {"success": False, "error": "x"})):
        sub = tmp_path / str(n)
        sub.mkdir()
        driver, proc, out = _driver(sub)
        _feed_run(out, "HW-INCOMPLETE: остался шаг")
        assert _read_prompt(proc)["message"] == CONTINUE_TEXT
        with open(out, "ab") as handle:
            handle.write(json.dumps({"type": "response", "id": hw_switch.PROMPT_ID, "command": "prompt",
                                     **response}).encode() + b"\n")
        deadline = time.time() + 10
        while not driver._settled and time.time() < deadline:
            time.sleep(0.01)
        proc.rc = 0
        result = driver.finish(10)
        assert result["auto_continues"] == 1 and result["incomplete_reported"] is True


def test_a_repeated_settled_without_a_new_turn_continues_once(tmp_path):
    """Два agent_settled подряд без нового хода — одно продолжение, и stdin остаётся открыт
    до хода продолжения: дубль прошлого прогона не обрывает принятое продолжение (ревью
    sol-pi 10.12, круги 2 и 3)."""
    driver, proc, out = _driver(tmp_path)
    _feed_run(out, "HW-INCOMPLETE: остался шаг")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    with open(out, "ab") as handle:
        handle.write(json.dumps({"type": "agent_settled"}).encode() + b"\n")
    assert _read_prompt(proc, 1.0) is None
    assert not proc.stdin.closed and driver.is_alive()  # драйвер ждёт ход продолжения
    _feed_run(out, "Всё сделано: код и тесты.")
    deadline = time.time() + 10
    while not proc.stdin.closed and time.time() < deadline:
        time.sleep(0.01)
    assert proc.stdin.closed  # новый финал закрыл stdin штатно
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 1 and result["incomplete_reported"] is False


def test_a_continue_that_never_starts_ends_with_the_incomplete_mark(tmp_path, monkeypatch):
    """Дубль agent_settled, а хода продолжения нет: драйвер не висит дольше
    CONTINUE_START_S и помечает итог незаконченным."""
    import hw_switch
    monkeypatch.setattr(hw_switch, "CONTINUE_START_S", 0.3)
    driver, proc, out = _driver(tmp_path)
    _feed_run(out, "HW-INCOMPLETE: остался шаг")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    with open(out, "ab") as handle:
        handle.write(json.dumps({"type": "agent_settled"}).encode() + b"\n")
    deadline = time.time() + 10
    while not proc.stdin.closed and time.time() < deadline:
        time.sleep(0.01)
    assert proc.stdin.closed
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 1 and result["incomplete_reported"] is True


def test_a_broken_stdin_on_continue_keeps_the_incomplete_mark(tmp_path):
    """pi закрыл читающий конец до записи продолжения (EPIPE): продолжение не ушло и не
    засчитано, итог не чистый успех (круг 3, находка 3; круг 5)."""
    driver, proc, out = _driver(tmp_path)
    os.close(proc.read_fd)
    _feed_run(out, "HW-INCOMPLETE: остался шаг")
    deadline = time.time() + 10
    while not driver._settled and time.time() < deadline:
        time.sleep(0.01)
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 0 and result["incomplete_reported"] is True


def test_continues_of_earlier_attempts_count_toward_the_job_limit(tmp_path):
    """Лимит — на всё задание: повтор процесса после прежних продолжений их не обнуляет
    (находка 6)."""
    import hw_switch
    driver, proc, out = _driver(tmp_path, continues_used=hw_switch.MAX_AUTO_CONTINUE)
    _feed_run(out, "HW-INCOMPLETE: остался шаг")
    assert _read_prompt(proc, 1.0) is None
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 0 and result["incomplete_reported"] is True


@pytest.mark.parametrize("text, expected", [
    ("Готово. По условию коммит не создан, правки в рабочем дереве.", False),
    ("**Готово.** Экспорт не реализован — вне задачи.", False),
    ("Done. Not implemented: CSV export, out of scope.", False),
    ("HW-INCOMPLETE: шаг 2\nБлокер: `npm ci` — нет сети\n```text\nENOTFOUND\n```", False),
    ("Задача не завершена: осталась миграция.\n```text\nENV_PROBLEM: пример из документации\n```", True),
    ("Готовлю отчёт: задача не завершена, осталась миграция.", True),
    ("HW-INCOMPLETE: шаг 2\n````md\n```text\nx\n```\nBlocker: пример из инструкции\n````", True),
    ("HW-INCOMPLETE: шаг 2\n````md\n```\nBlocker: пример внутри примера\n````", True),
    ("    ```\nЗадача не завершена.\nBlocker: `npm ci` — нет сети", False),
    ("HW-INCOMPLETE: шаг 2\n````md\nпример\n````\nBlocker: `npm ci` — нет сети", False),
])
def test_done_lead_blocker_anywhere_and_fenced_examples(text, expected):
    """Находка 5: «Готово» в начале — сдано; блокер на своей строке важнее маркера; пример
    ENV_PROBLEM внутри блока кода блокером не считается."""
    import hw_switch
    assert hw_switch.incomplete_report(text) is expected


def _wrap_may_continue(monkeypatch, before):
    """Driver с обёрткой над настоящим may_continue из hw_run: before(job, check) готовит
    состояние прямо перед проверкой, затем зовётся сама проверка hw_run."""
    import hw_switch
    real = hw_switch.Driver
    calls = []

    class Wrapped(real):
        def __init__(self, proc, job, *args, **kwargs):
            check = kwargs.get("may_continue")

            def wrapped(send):
                before(job, check)
                sent = []
                check(lambda: (sent.append(True), send()))
                calls.append(bool(sent))
            kwargs["may_continue"] = wrapped if check is not None else None
            super().__init__(proc, job, *args, **kwargs)
    monkeypatch.setattr(hw_switch, "Driver", Wrapped)
    return calls


def test_hw_run_does_not_continue_a_job_cancelled_before_the_send(swenv, monkeypatch):
    """Связка hw_run: отмена записана в status.json раньше, чем драйвер узнал о смерти
    процесса, — настоящая проверка hw_run запрещает продолжение (находка 1)."""
    def cancel(job, check):
        with hw_run.job_lock(job):
            hw_run.write_json(job / "status.json", {**hw_run.read_json(job / "status.json"),
                                                    "state": "cancelled"})
    calls = _wrap_may_continue(monkeypatch, cancel)
    result = _impl_run(swenv, monkeypatch, final_texts=["HW-INCOMPLETE: шаг 2"], turns="1")
    assert calls == [False]
    assert "auto_continues" not in result
    assert sum(r.get("kind") == "turn" for r in log_rows(swenv)) == 1  # второго прогона не было


def test_hw_run_does_not_continue_past_the_job_deadline(swenv, monkeypatch):
    """Срок задания вышел к моменту отправки: настоящая проверка hw_run отказывает."""
    def expire(job, check):
        check.__kwdefaults__["deadline"] = time.monotonic() - 1
    calls = _wrap_may_continue(monkeypatch, expire)
    result = _impl_run(swenv, monkeypatch, final_texts=["HW-INCOMPLETE: шаг 2"], turns="1")
    assert calls == [False]
    assert "auto_continues" not in result
    assert sum(r.get("kind") == "turn" for r in log_rows(swenv)) == 1


def test_hw_run_counts_continues_across_a_premature_retry(swenv, monkeypatch):
    """Автоповтор после premature_finish не обнуляет предел: второй процесс получает счёт
    первого и не продолжает (находка 6: было 4 продолжения на задание)."""
    import hw_switch
    workdir = swenv / "repo"
    workdir.mkdir(exist_ok=True)
    for args in (["init", "-q"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
                                  "--allow-empty", "-m", "base"]):
        subprocess.run(["git", "-C", str(workdir), *args], check=True, capture_output=True)
    texts = ["Задача не выполнена: код не изменён"] * 6
    result = _impl_run(swenv, monkeypatch, final_texts=texts, turns="1")
    assert result.get("auto_continues") == hw_switch.MAX_AUTO_CONTINUE
    turns = sum(r.get("kind") == "turn" for r in log_rows(swenv))
    assert len({r["pid"] for r in log_rows(swenv)}) == 2, result.get("reason")  # повтор действительно был
    assert turns == hw_switch.MAX_AUTO_CONTINUE + 2, turns  # 3 прогона первого процесса + 1 повтора


def test_hw_run_does_not_continue_when_the_status_cannot_be_read(swenv, monkeypatch):
    """Статус задания не прочитать — продолжения нет (надзорный _cancelled такой сбой
    глотает, проверка продолжения — нет; круг 3, находка 4)."""
    def break_status(job, check):
        (job / "status.json").unlink()
    calls = _wrap_may_continue(monkeypatch, break_status)
    result = _impl_run(swenv, monkeypatch, final_texts=["HW-INCOMPLETE: шаг 2"], turns="1")
    assert calls == []  # проверка бросила исключение до записи в calls: драйвер счёл это отказом
    assert "auto_continues" not in result
    assert sum(r.get("kind") == "turn" for r in log_rows(swenv)) == 1


def test_a_failed_relaunch_keeps_the_continues_of_earlier_attempts(swenv):
    """Popen повтора отказал: квитанция отказа несёт счёт продолжений прежних попыток
    (круг 3, находка 6)."""
    job = hw_run.jobs_root() / "job-20261210T000000-abcdef"
    result = hw_run._launch_failed(job, job_id=job.name, agent_id="glm-pi", effort=None,
                                   started=time.time(), exc=OSError(2, "x"), task_id=None,
                                   owner=None, auto_continues=2)
    assert result["auto_continues"] == 2 and result["reason"] == "launch_error"


def test_the_incomplete_mark_follows_the_last_report_on_every_ending(tmp_path):
    """Пометка итога — по последнему отчёту, на любом пути конца (круг 4, находки 3–5):
    предел, выход pi сразу после отчёта, отказ проверки; чистый финал продолжения — без неё."""
    import hw_switch
    # выход с кодом 0 сразу после третьего незаконченного финала
    (tmp_path / "a").mkdir()
    driver, proc, out = _driver(tmp_path / "a")
    for _ in range(hw_switch.MAX_AUTO_CONTINUE):
        _feed_run(out, "HW-INCOMPLETE: шаг")
        assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    _feed_run(out, "HW-INCOMPLETE: шаг")
    proc.rc = 0
    assert driver.finish(10)["incomplete_reported"] is True
    # отказ проверки (нечитаемый статус) — без продолжения, но с пометкой
    def broken(send):
        raise OSError("нет status.json")
    (tmp_path / "b").mkdir()
    driver, proc, out = _driver(tmp_path / "b", may_continue=broken)
    _feed_run(out, "HW-INCOMPLETE: шаг")
    assert _read_prompt(proc, 1.0) is None
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 0 and result["incomplete_reported"] is True


def test_any_event_of_the_continued_run_counts_as_its_start(tmp_path, monkeypatch):
    """agent_start/turn_start продолжения — уже его начало: дубль settled и долгий первый
    ответ провайдера не закрывают stdin посреди хода (круг 4, находка 2)."""
    import hw_switch
    monkeypatch.setattr(hw_switch, "CONTINUE_START_S", 0.3)
    driver, proc, out = _driver(tmp_path)
    _feed_run(out, "HW-INCOMPLETE: остался шаг")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    with open(out, "ab") as handle:
        for event in ({"type": "agent_settled"}, {"type": "agent_start"}, {"type": "turn_start"}):
            handle.write(json.dumps(event).encode() + b"\n")
    time.sleep(1.0)  # дольше CONTINUE_START_S: ход уже идёт, stdin обязан остаться открыт
    assert not proc.stdin.closed
    _feed_run(out, "Всё сделано.")
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 1 and result["incomplete_reported"] is False


def test_the_start_deadline_is_checked_while_output_keeps_flowing(tmp_path, monkeypatch):
    """Срок CONTINUE_START_S проверяется и при непрерывном выводе (круг 4, находка 6)."""
    import hw_switch
    monkeypatch.setattr(hw_switch, "CONTINUE_START_S", 0.2)
    driver, proc, out = _driver(tmp_path)
    _feed_run(out, "HW-INCOMPLETE: остался шаг")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    stop_at = time.time() + 3
    while time.time() < stop_at and not proc.stdin.closed:
        with open(out, "ab") as handle:  # только дубли прошлого прогона, без начала нового
            handle.write(json.dumps({"type": "agent_settled"}).encode() + b"\n")
        time.sleep(0.01)
    assert proc.stdin.closed
    proc.rc = 0
    driver.finish(10)


def test_hw_run_cancel_cannot_slip_between_the_check_and_the_write(swenv, monkeypatch):
    """Проверка статуса и запись продолжения идут под замком задания: cancel, начатый
    между проверкой и записью, ждёт этот замок и пишет cancelled только после записи
    (круг 4, находка 1). Без замка статус успел бы стать cancelled до записи."""
    import hw_switch
    import threading as _threading
    real = hw_switch.Driver
    seen = {}

    class Racing(real):
        def __init__(self, proc, job, *args, **kwargs):
            check = kwargs["may_continue"]

            def racing(send):
                def late_send():
                    worker = _threading.Thread(target=hw_run.cancel_job, args=(job,))
                    worker.start()
                    seen["worker"] = worker
                    time.sleep(0.5)  # без замка cancel_job за это время записал бы cancelled
                    seen["state_at_write"] = json.loads((job / "status.json").read_text())["state"]
                    send()
                check(late_send)
            kwargs["may_continue"] = racing
            super().__init__(proc, job, *args, **kwargs)
    monkeypatch.setattr(hw_switch, "Driver", Racing)
    _impl_run(swenv, monkeypatch, final_texts=["HW-INCOMPLETE: шаг 2"], turns="1")
    seen["worker"].join(10)
    assert seen["state_at_write"] == "running"


def test_an_empty_error_turn_does_not_erase_the_unfinished_report(tmp_path):
    """Продолжение кончилось ходом с ошибкой без текста: пометка — по последнему настоящему
    отчёту (круг 5, находка 1)."""
    driver, proc, out = _driver(tmp_path)
    _feed_run(out, "HW-INCOMPLETE: шаг 2")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    message = {"role": "assistant", "model": "old-model", "stopReason": "error", "content": []}
    with open(out, "ab") as handle:
        for event in ({"type": "agent_start"}, {"type": "message_start", "message": {"role": "assistant"}},
                      {"type": "message_end", "message": message}, {"type": "agent_settled"}):
            handle.write(json.dumps(event).encode() + b"\n")
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 1 and result["incomplete_reported"] is True


def test_a_service_event_is_not_the_start_and_a_late_start_reopens(tmp_path, monkeypatch):
    """Служебное событие (entry_appended) не начало продолжения; дубль settled до agent_start
    не закрывает stdin начавшемуся прогону (круг 5, находка 3)."""
    driver, proc, out = _driver(tmp_path)
    _feed_run(out, "HW-INCOMPLETE: шаг 2")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    with open(out, "ab") as handle:
        for event in ({"type": "entry_appended"}, {"type": "agent_settled"}, {"type": "agent_start"}):
            handle.write(json.dumps(event).encode() + b"\n")
    time.sleep(0.5)
    assert not proc.stdin.closed
    _feed_run(out, "Всё сделано.")
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 1 and result["incomplete_reported"] is False


def test_the_start_deadline_ends_the_reader_under_a_flood_and_in_silence(tmp_path, monkeypatch):
    """Срок начала продолжения: поток только дублей не держит stdin открытым, полная тишина
    после отправки — тоже (круг 5, находка 2)."""
    import hw_switch
    monkeypatch.setattr(hw_switch, "CONTINUE_START_S", 0.3)
    (tmp_path / "flood").mkdir()
    driver, proc, out = _driver(tmp_path / "flood")
    _feed_run(out, "HW-INCOMPLETE: шаг")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    batch = (json.dumps({"type": "agent_settled"}) + "\n").encode() * 20000  # больше одного чтения
    stop_at = time.time() + 5
    while time.time() < stop_at and not proc.stdin.closed:
        with open(out, "ab") as handle:
            handle.write(batch)
    assert proc.stdin.closed
    proc.rc = 0
    driver.finish(10)
    (tmp_path / "quiet").mkdir()
    driver, proc, out = _driver(tmp_path / "quiet")
    _feed_run(out, "HW-INCOMPLETE: шаг")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    stop_at = time.time() + 5
    while time.time() < stop_at and not proc.stdin.closed:
        time.sleep(0.02)
    assert proc.stdin.closed
    proc.rc = 0
    assert driver.finish(10)["incomplete_reported"] is True


def test_an_undeliverable_continue_is_dropped_not_sent_later(tmp_path, monkeypatch):
    """Промпт, который не ушёл с первой попытки записи, выброшен из очереди: позже, после
    отмены или срока, он не уйдёт (круги 5 и 6)."""
    driver, proc, out = _driver(tmp_path)
    real_flush = driver._flush
    blocked = {"on": True}

    def flush():
        if blocked["on"] and driver._out:
            return  # труба полна: запись не идёт
        real_flush()
    monkeypatch.setattr(driver, "_flush", flush)
    _feed_run(out, "HW-INCOMPLETE: шаг")
    deadline = time.time() + 5
    while not driver._settled and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.4)
    blocked["on"] = False
    assert _read_prompt(proc, 1.0) is None and not driver._out
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 0 and result["incomplete_reported"] is True


def test_a_tool_use_turn_text_does_not_replace_the_report(tmp_path):
    """Реплика хода toolUse («Проверю сборку») — не отчёт: прогон продолжения, кончившийся
    пустой ошибкой после неё, оставляет пометку по прежнему HW-INCOMPLETE (круг 6, находка 3)."""
    driver, proc, out = _driver(tmp_path)
    _feed_run(out, "HW-INCOMPLETE: шаг 2")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    say = {"role": "assistant", "model": "old-model", "stopReason": "toolUse",
           "content": [{"type": "text", "text": "Проверю сборку."}]}
    fail = {"role": "assistant", "model": "old-model", "stopReason": "error", "content": []}
    with open(out, "ab") as handle:
        for event in ({"type": "agent_start"}, {"type": "message_start", "message": {"role": "assistant"}},
                      {"type": "message_end", "message": say},
                      {"type": "message_start", "message": {"role": "assistant"}},
                      {"type": "message_end", "message": fail}, {"type": "agent_settled"}):
            handle.write(json.dumps(event).encode() + b"\n")
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 1 and result["incomplete_reported"] is True


def test_a_start_already_in_stdout_counts_even_if_the_deadline_passed_meanwhile(tmp_path, monkeypatch):
    """Начало продолжения уже лежит в stdout, а срок истёк, пока драйвер был занят (медленный
    on_continue на замке): начало засчитывается, stdin не закрывается (круг 6, находка 2)."""
    import hw_switch
    monkeypatch.setattr(hw_switch, "CONTINUE_START_S", 0.2)
    out_holder = {}

    def slow_on_continue(count, key):
        with open(out_holder["out"], "ab") as handle:  # pi начал продолжение сразу
            handle.write(json.dumps({"type": "agent_start"}).encode() + b"\n")
        time.sleep(0.5)  # дольше срока: драйвер ждал замок задания
    (tmp_path / "j").mkdir()
    job = tmp_path / "j" / "job"
    job.mkdir()
    out = job / "stdout.txt"
    out.write_bytes(b"")
    out_holder["out"] = out
    proc = _FakeProc()
    driver = hw_switch.Driver(proc, job, "сделай всё", "old", task_mode="implementation",
                              on_continue=slow_on_continue)
    driver.start()
    assert _read_prompt(proc)["message"] == "сделай всё"
    _feed_run(out, "HW-INCOMPLETE: шаг 2")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    time.sleep(0.8)
    assert not proc.stdin.closed
    _feed_run(out, "Всё сделано.")
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 1 and result["incomplete_reported"] is False


def test_hw_run_never_writes_the_continue_after_the_job_deadline(swenv, monkeypatch):
    """Срок вышел, пока stdin был занят: запись продолжения — одна попытка сразу после
    проверки под замком, повторов после срока нет (круг 6, находка 1)."""
    import hw_switch
    real = hw_switch.Driver
    seen = {"writes": 0}

    class Busy(real):
        def _flush(self):
            if self._continue_pending is False and self._out and b"\"prompt\"" in bytes(self._out) \
                    and self.auto_continues == 0 and self.turns:
                seen["writes"] += 1
                return  # труба полна в момент записи продолжения
            return super()._flush()
    monkeypatch.setattr(hw_switch, "Driver", Busy)
    result = _impl_run(swenv, monkeypatch, final_texts=["HW-INCOMPLETE: шаг 2"], turns="1")
    assert seen["writes"] == 1  # одна попытка, без повторов до или после срока
    assert "auto_continues" not in result
    assert result.get("incomplete_reported") is True
    assert sum(r.get("kind") == "turn" for r in log_rows(swenv)) == 1


def test_a_length_truncated_turn_does_not_replace_the_report(tmp_path):
    """Обрезанный по длине ответ продолжения (stopReason=length) — не новый отчёт: пометка по
    прежнему HW-INCOMPLETE (круг 7, находка 1)."""
    driver, proc, out = _driver(tmp_path)
    _feed_run(out, "HW-INCOMPLETE: шаг 2")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    _feed_run(out, "Начинаю шаг 2: сначала правлю схему, затем", stop="length")
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 1 and result["incomplete_reported"] is True


def test_a_refused_write_is_not_retried_by_a_duplicate_settled(tmp_path, monkeypatch):
    """Запись продолжения не прошла (EAGAIN): дубль agent_settled по тому же отчёту не делает
    второй попытки (круг 7, находка 2)."""
    driver, proc, out = _driver(tmp_path)
    attempts = {"n": 0}
    real_flush = driver._flush

    def flush():
        if driver._out and b"\"prompt\"" in bytes(driver._out) and driver.turns:
            attempts["n"] += 1
            return
        real_flush()
    monkeypatch.setattr(driver, "_flush", flush)
    _feed_run(out, "HW-INCOMPLETE: шаг")
    with open(out, "ab") as handle:
        handle.write(json.dumps({"type": "agent_settled"}).encode() + b"\n")
    time.sleep(0.5)
    proc.rc = 0
    result = driver.finish(10)
    assert attempts["n"] == 1
    assert result["auto_continues"] == 0 and result["incomplete_reported"] is True


@pytest.mark.parametrize("stop", ["error", "aborted", "length", "toolUse", "someFutureReason"])
def test_a_broken_off_continued_reply_does_not_replace_the_report(tmp_path, stop):
    """Обрывок ответа продолжения с ненормальным концом — не отчёт (круг 8)."""
    driver, proc, out = _driver(tmp_path)
    _feed_run(out, "HW-INCOMPLETE: шаг 2")
    assert _read_prompt(proc)["message"] == CONTINUE_TEXT
    _feed_run(out, "Готово, всё сдел", stop=stop)
    proc.rc = 0
    result = driver.finish(10)
    assert result["auto_continues"] == 1 and result["incomplete_reported"] is True


def test_exit_during_reader_poll_drains_last_events_without_continuing(tmp_path, monkeypatch):
    driver, proc, out = _driver(tmp_path)

    def publish_exit():
        if proc.rc is None:
            _feed_run(out, "HW-INCOMPLETE: pending work")
            proc.rc = 0
        return proc.rc

    # Deliver the final bytes after the reader sees EOF, before it observes exit.
    monkeypatch.setattr(proc, "poll", publish_exit)
    driver.join(10)  # Only the reader can trigger exit before finish sets stop.
    assert not driver.is_alive() and proc.rc == 0
    assert _read_prompt(proc, 1.0) is None
    result = driver.finish(10)
    assert proc.rc == 0
    assert result["auto_continues"] == 0
    assert result["incomplete_reported"] is True
