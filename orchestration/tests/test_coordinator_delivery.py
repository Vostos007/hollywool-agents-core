"""Координаторная доставка (unit 3): перенос проверенной реализации в orchestration.

Контракты раунда 3 (живой инцидент run_b60dca9411d4) переносятся дословно:
у продюсера НЕТ запроса квитанции потребителя, отправка в очередь — НИКОГДА не
доставка (честный pending rc 3 + durable fallback, message_id держится);
привязка — по метаданным Run; битое состояние — fail closed rc 4; краш-семантика
AT-LEAST-ONCE. Новое юнита 3: дедупликация по `task + transition + attempt +
result_hash` и статус acknowledged (--ack, идемпотентно).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "orchestration" / "coordinator_delivery.py"

WORKER = "term_worker-0000"
REVIEWER = "term_reviewer-0000"
COORD = "term_coord-0000"


def fingerprint(run: str, text: str) -> str:
    """Зеркало совместимого отпечатка (литерально, нарочно)."""
    return hashlib.sha256(f"{run}\n{text}".encode()).hexdigest()[:16]


def event_id(task, transition, attempt, result_hash) -> str:
    core = json.dumps(
        {"task": task or "", "transition": transition or "",
         "attempt": attempt or "", "result_hash": result_hash or ""},
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(core.encode()).hexdigest()[:16]


def run_show_json(handle: str) -> str:
    return json.dumps({"ok": True, "result": {"run": {"id": "run_test", "coordinator_handle": handle}}})


STUB_ORCA = """\
import json, os, sys
from pathlib import Path

verb = sys.argv[2] if len(sys.argv) > 2 else ""
if verb == "run-show":
    sys.stdout.write(Path(os.environ["FAKE_RUNSHOW_FILE"]).read_text(encoding="utf-8"))
    raise SystemExit(0)
if verb == "send":
    body = sys.argv[sys.argv.index("--body") + 1]
    log = Path(os.environ["FAKE_SEND_LOG"])
    with log.open("a", encoding="utf-8") as handle:
        handle.write(body.replace("\\n", "\\\\n") + "\\n")
    if os.environ.get("FAKE_SEND_OK", "1") != "1":
        print("fake queue refused", file=sys.stderr)
        raise SystemExit(1)
    seq = len(log.read_text(encoding="utf-8").splitlines())
    print(json.dumps({"ok": True, "result": {"message": {"id": f"msg_fake_{seq}"}}}))
    raise SystemExit(0)
print(f"fake_orca: unknown verb {verb!r}", file=sys.stderr)
raise SystemExit(1)
"""


def make_env(tmp_path: Path, registered_handle: str = COORD):
    fake = tmp_path / "fake_orca.py"
    fake.write_text(STUB_ORCA, encoding="utf-8")
    env = dict(os.environ)
    env["FAKE_SEND_LOG"] = str(tmp_path / "fake_send.log")
    env["FAKE_RUNSHOW_FILE"] = str(tmp_path / "fake_runshow.json")
    (tmp_path / "fake_runshow.json").write_text(run_show_json(registered_handle), encoding="utf-8")
    return env, fake


def run_script(state: Path, env: dict, text: str, coord: str = COORD,
               extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable, str(SCRIPT),
            "--run", "run_test", "--coordinator", coord,
            "--worker", WORKER, "--reviewer", REVIEWER,
            "--text", text, "--state-file", str(state),
            "--orca-cmd", sys.executable, env["FAKE_RUNSHOW_FILE"].replace("fake_runshow.json", "fake_orca.py"),
            *extra,
        ],
        env=env, capture_output=True, text=True, check=False,
    )


# --- Перенесённые контракты раунда 3 ------------------------------------------


def test_queue_send_without_consumer_ack_stays_pending(tmp_path: Path) -> None:
    """Отправка в очередь — НИКОГДА не доставка: rc 3, pending, message_id
    удержан; повтор ничего не шлёт в очередь и остаётся pending."""
    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    fp = fingerprint("run_test", "honest probe")

    proc = run_script(state, env, "honest probe")
    assert proc.returncode == 3, (proc.stdout, proc.stderr)
    assert "NOT delivered" in proc.stderr
    recorded = json.loads(state.read_text(encoding="utf-8"))
    assert recorded[fp]["status"] == "pending"
    assert recorded[fp]["message_id"] == "msg_fake_1"
    assert len(list((state.parent / "fallback").glob("*.md"))) == 1

    proc2 = run_script(state, env, "honest probe")
    assert proc2.returncode == 3
    lines = Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, f"pending-повтор отправил второе сообщение: {lines}"


def test_pending_retry_retains_message_id_and_sends_nothing_new(tmp_path: Path) -> None:
    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    first = run_script(state, env, "dedup probe")
    assert first.returncode == 3
    message_id = json.loads(state.read_text(encoding="utf-8"))[
        fingerprint("run_test", "dedup probe")]["message_id"]
    assert message_id == "msg_fake_1"

    second = run_script(state, env, "dedup probe")
    assert second.returncode == 3
    assert "retaining queued message msg_fake_1; no duplicate send" in second.stderr
    lines = Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "attempt 2" in second.stderr


def test_queue_refusal_is_retried_with_a_new_send(tmp_path: Path) -> None:
    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    env["FAKE_SEND_OK"] = "0"
    first = run_script(state, env, "retry probe")
    assert first.returncode == 3 and "queue refused" in first.stderr
    # Отказ очереди = нет message_id: повтор ДОЛЖЕН попытаться снова (стаб
    # пишет тело в лог и при отказе — второй строкой видна новая попытка).
    env["FAKE_SEND_OK"] = "1"
    second = run_script(state, env, "retry probe")
    assert second.returncode == 3
    lines = Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2, f"ожидали новую попытку отправки, строк {len(lines)}"
    assert '"message_id": "msg_fake_2"' in state.read_text(encoding="utf-8")


def test_concurrent_calls_send_exactly_one_message(tmp_path: Path) -> None:
    """flock сериализует одноимённых доставщиков: ровно ОДНО сообщение очереди."""
    env, fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    argv = [
        sys.executable, str(SCRIPT),
        "--run", "run_test", "--coordinator", COORD,
        "--worker", WORKER, "--reviewer", REVIEWER,
        "--text", "concurrent probe", "--state-file", str(state),
        "--orca-cmd", sys.executable, str(fake),
    ]
    procs = [subprocess.Popen(argv, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) for _ in range(2)]
    rcs = [p.wait() for p in procs]
    assert all(rc in (0, 3) for rc in rcs), rcs
    lines = Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, f"параллельные доставщики дали {len(lines)} сообщений"


def test_legacy_delivered_marker_is_never_written_by_queue_send(tmp_path: Path) -> None:
    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    proc = run_script(state, env, "regression probe")
    assert proc.returncode == 3
    assert '"status": "delivered"' not in state.read_text(encoding="utf-8")


def test_legacy_delivered_state_migrates_to_pending_without_resend(tmp_path: Path) -> None:
    """Раунды 1–3 фабриковали delivered: миграция в честный pending с
    сохранением message_id (второго сообщения нет), fallback обновлён, rc 3."""
    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    fp = fingerprint("run_test", "legacy probe")
    state.write_text(json.dumps({fp: {
        "status": "delivered",
        "coordinator_handle": COORD,
        "message_id": "msg_legacy",
        "at": "2026-09-08T00:00:00+00:00",
    }}), encoding="utf-8")

    proc = run_script(state, env, "legacy probe")
    assert proc.returncode == 3, (proc.stdout, proc.stderr)
    log = Path(env["FAKE_SEND_LOG"])
    assert not log.exists() or log.read_text(encoding="utf-8") == ""
    recorded = json.loads(state.read_text(encoding="utf-8"))[fp]
    assert recorded["status"] == "pending"
    assert recorded["message_id"] == "msg_legacy"
    assert len(list((state.parent / "fallback").glob("*.md"))) == 1


def test_wrong_binding_from_run_show_metadata_blocks(tmp_path: Path) -> None:
    env, _fake = make_env(tmp_path, registered_handle=WORKER)
    state = tmp_path / "state.json"
    proc = run_script(state, env, "metadata probe", coord=COORD)
    assert proc.returncode == 2
    assert "registers coordinator_handle" in proc.stderr
    assert not Path(env["FAKE_SEND_LOG"]).exists() \
        or Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8") == ""


def test_mis_bound_run_worker_as_coordinator_blocks(tmp_path: Path) -> None:
    env, _fake = make_env(tmp_path, registered_handle=WORKER)
    state = tmp_path / "state.json"
    proc = run_script(state, env, "mis-bound probe", coord=WORKER)
    assert proc.returncode == 2
    assert "MIS-BOUND" in proc.stderr


def test_corrupt_state_fails_closed(tmp_path: Path) -> None:
    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    state.write_text("{ not json", encoding="utf-8")
    proc = run_script(state, env, "corrupt probe")
    assert proc.returncode == 4
    assert "corrupt" in proc.stderr
    assert not Path(env["FAKE_SEND_LOG"]).exists() \
        or Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8") == ""
    assert state.read_text(encoding="utf-8") == "{ not json"


def test_crash_before_save_resends_at_least_once(tmp_path: Path, monkeypatch) -> None:
    """Краш после приёмом очередью и до save_state теряет message_id — повтор
    шлёт заново. AT-LEAST-ONCE по крашам; exactly-once не заявляется."""
    import importlib.util

    env, _fake = make_env(tmp_path)
    for key, value in env.items():
        if key.startswith("FAKE_"):
            monkeypatch.setenv(key, value)
    state = tmp_path / "state.json"

    spec = importlib.util.spec_from_file_location("cd_crash", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    argv = [
        "--run", "run_test", "--coordinator", COORD,
        "--worker", WORKER, "--reviewer", REVIEWER,
        "--text", "crash probe", "--state-file", str(state),
        "--orca-cmd", sys.executable, str(Path(env["FAKE_RUNSHOW_FILE"]).parent / "fake_orca.py"),
    ]

    def _boom(*a, **kw):
        raise RuntimeError("simulated crash before save_state")

    monkeypatch.setattr(module, "save_state", _boom)
    with pytest.raises(RuntimeError):
        module.main(argv)
    assert len(Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()) == 1

    proc = run_script(state, env, "crash probe")
    assert proc.returncode == 3
    lines = Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2, f"ожидали повторную отправку, вышло {len(lines)}"
    recorded = json.loads(state.read_text(encoding="utf-8"))
    assert recorded[fingerprint("run_test", "crash probe")]["status"] == "pending"


# --- Новое юнита 3: дедуп события и acknowledged -------------------------------


def test_event_id_dedups_by_task_transition_attempt_result_hash(tmp_path: Path) -> None:
    """Одно событие (`task+transition+attempt+result_hash`) — одна запись
    состояния: повтор с теми же полями НЕ шлёт второе сообщение; новая попытка
    или новый result_hash — ДРУГОЙ event_id и новая отправка."""
    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    binding = ("--task", "task_1", "--transition", "accepted",
               "--attempt", "1", "--result-hash", "aa11")
    first = run_script(state, env, "ПРИНЯТО: VERDICT.md", extra=binding)
    assert first.returncode == 3
    same = run_script(state, env, "ПРИНЯТО: VERDICT.md", extra=binding)
    assert same.returncode == 3
    lines = Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, "повтор того же события не шлёт в очередь"

    # Новая попытка — новое событие.
    run_script(state, env, "ПРИНЯТО: VERDICT.md",
               extra=("--task", "task_1", "--transition", "accepted",
                      "--attempt", "2", "--result-hash", "aa11"))
    assert len(Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()) == 2

    # Новый result_hash при той же попытке — новое событие.
    run_script(state, env, "ПРИНЯТО: VERDICT.md",
               extra=("--task", "task_1", "--transition", "accepted",
                      "--attempt", "2", "--result-hash", "bb22"))
    lines = Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3

    recorded = json.loads(state.read_text(encoding="utf-8"))
    ids = {
        event_id("task_1", "accepted", "1", "aa11"),
        event_id("task_1", "accepted", "2", "aa11"),
        event_id("task_1", "accepted", "2", "bb22"),
    }
    assert ids <= set(recorded), "каждое событие — своя запись состояния"


def test_acknowledged_event_is_suppressed_without_resend(tmp_path: Path) -> None:
    """--ack помечает событие подтверждённым (идемпотентно); следующий прогон
    по нему — rc 0 (suppressed) БЕЗ обращения к очереди."""
    env, fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    binding = ("--task", "task_2", "--transition", "accepted",
               "--attempt", "1", "--result-hash", "cc33")
    assert run_script(state, env, "ПРИНЯТО: V.md", extra=binding).returncode == 3
    fp = event_id("task_2", "accepted", "1", "cc33")

    ack = subprocess.run(
        [sys.executable, str(SCRIPT), "--ack", fp, "--state-file", str(state)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert ack.returncode == 0
    entry = json.loads(state.read_text(encoding="utf-8"))[fp]
    assert entry["status"] == "acknowledged"

    after = run_script(state, env, "ПРИНЯТО: V.md", extra=binding)
    assert after.returncode == 0, "подтверждённое событие подавлено"
    assert "SUPPRESSED" in after.stderr
    lines = Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, "подавленное событие в очередь не ходит"

    # Повторный ack идемпотентен.
    again = subprocess.run(
        [sys.executable, str(SCRIPT), "--ack", fp, "--state-file", str(state)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert again.returncode == 0


def test_starting_the_command_is_not_a_receipt(tmp_path: Path) -> None:
    """Запуск команды — не квитанция: rc 3 pending, пока нет --ack; текст
    содержит нонc event_id, чтобы потребитель мог подтвердить именно событие."""
    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    binding = ("--task", "task_3", "--transition", "accepted",
               "--attempt", "1", "--result-hash", "dd44")
    proc = run_script(state, env, "ПРИНЯТО: X.md", extra=binding)
    assert proc.returncode == 3
    body = Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()[0]
    fp = event_id("task_3", "accepted", "1", "dd44")
    assert f"[coordinator-delivery {fp}]" in body, "нонc события обязан ехать в теле"
    recorded = json.loads(state.read_text(encoding="utf-8"))[fp]
    assert recorded["status"] == "pending", "запуск команды квитанцией не является"


def test_legacy_argv_without_event_fields_still_works(tmp_path: Path) -> None:
    """Контракт совместимости: вызов раунда 3 (только run+text) работает,
    event_id считается по run+text, состояние — те же записи."""
    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    proc = run_script(state, env, "shim probe")
    assert proc.returncode == 3
    recorded = json.loads(state.read_text(encoding="utf-8"))
    assert fingerprint("run_test", "shim probe") in recorded


def test_v2_event_table_requires_exact_response_header_not_mtime(tmp_path: Path) -> None:
    from orchestration.coordinator_delivery import canonical_event_id

    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    text = "CI_RED: repair this run"
    identity = dict(repo="/repo/demo", task="task_7", transition="CI_RED",
                    attempt="4", sha="a" * 40, fingerprint_value="fp-77")
    fp = canonical_event_id(**identity)
    binding = (
        "--repo", identity["repo"], "--task", identity["task"],
        "--event-type", identity["transition"], "--attempt", identity["attempt"],
        "--sha", identity["sha"], "--fingerprint", identity["fingerprint_value"],
    )
    assert run_script(state, env, text, extra=binding).returncode == 3
    first = json.loads(state.read_text(encoding="utf-8"))[fp]
    assert first["status"] == "pending" and first["notified"] is False
    first_seen = first["first_seen"]
    assert first["identity"]["repo"] == identity["repo"]

    legacy = fingerprint("run_test", text)
    # The old key aliases the canonical event so an old relay can observe its ack.
    assert json.loads(state.read_text(encoding="utf-8"))[legacy]["event_id"] == fp
    sent = Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()
    assert len(sent) == 1

    ack = subprocess.run(
        [sys.executable, str(SCRIPT), "--ack", fp, "--state-file", str(state)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert ack.returncode == 0
    notified = json.loads(state.read_text(encoding="utf-8"))[fp]
    assert notified["notified"] is True and notified["done"] is False
    assert notified["first_seen"] == first_seen

    wrong = tmp_path / "wrong.md"
    wrong.write_text(
        f"event_id: {fp}\nattempt: 3\nfingerprint: fp-77\n\n",
        encoding="utf-8",
    )
    os.utime(wrong, (time.time() + 3600, time.time() + 3600))
    wrong_proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--ack-artifact", str(wrong), "--state-file", str(state)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert wrong_proc.returncode == 2
    assert json.loads(state.read_text(encoding="utf-8"))[fp]["done"] is False

    answer = tmp_path / "REVIEW_VERDICT_4.md"
    answer.write_text(
        f"event_id: {fp}\nattempt: 4\nfingerprint: fp-77\n"
        f"repo: /repo/demo\ntask: task_7\nsha: {'a' * 40}\n\nПРИНЯТО\n",
        encoding="utf-8",
    )
    answer.touch()
    ok = subprocess.run(
        [sys.executable, str(SCRIPT), "--ack-artifact", str(answer), "--state-file", str(state)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert ok.returncode == 0
    completed = json.loads(state.read_text(encoding="utf-8"))[fp]
    assert completed["done"] is True and completed["status"] == "acknowledged"


@pytest.mark.parametrize("event_type", [
    "DRAFT_READY", "REVIEW_VERDICT", "PROBE_REQUEST", "ACCEPTED",
    "CI_RED", "ASK", "OWNER_DECISION",
])
def test_v2_event_table_accepts_every_transition_type(tmp_path: Path, event_type: str) -> None:
    from orchestration.coordinator_delivery import canonical_event_id

    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    binding = ("--repo", "/repo/demo", "--task", "task-table",
               "--event-type", event_type, "--attempt", "1",
               "--sha", "b" * 40, "--fingerprint", "fp-table")
    proc = run_script(state, env, f"event {event_type}", extra=binding)
    assert proc.returncode == 3
    fp = canonical_event_id("/repo/demo", "task-table", event_type, "1",
                            "b" * 40, "fp-table")
    entry = json.loads(state.read_text(encoding="utf-8"))[fp]
    assert entry["identity"]["type"] == event_type
    assert entry["done"] is False


def test_new_journal_alias_survives_legacy_reader_and_rollback(tmp_path: Path) -> None:
    """Old reader sees the queued alias; rollback retains its pending receipt."""
    from orchestration.coordinator_delivery import canonical_event_id

    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    text = "DRAFT_READY: draft"
    event_type = "DRAFT_READY"
    fp = canonical_event_id("/repo/demo", "task-compat", event_type, "2", "c" * 40, "fpc")
    legacy = fingerprint("run_test", text)
    binding = ("--repo", "/repo/demo", "--task", "task-compat",
               "--event-type", event_type, "--attempt", "2", "--sha", "c" * 40,
               "--fingerprint", "fpc")
    assert run_script(state, env, text, extra=binding).returncode == 3
    current = json.loads(state.read_text(encoding="utf-8"))
    old_reader_entry = current[legacy]
    assert old_reader_entry["event_id"] == fp and old_reader_entry["status"] == "pending"

    # Model rollback by retaining only fields the old relay understands.
    rolled_back = {legacy: {"status": old_reader_entry["status"],
                            "message_id": old_reader_entry["message_id"],
                            "fallback": old_reader_entry["fallback"]}}
    state.write_text(json.dumps(rolled_back), encoding="utf-8")
    old_retry = run_script(state, env, text)
    assert old_retry.returncode == 3
    assert "retaining queued message" in old_retry.stderr
    assert len(Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()) == 1
    state.write_text(json.dumps(rolled_back), encoding="utf-8")
    migrated_retry = run_script(state, env, text, extra=binding)
    assert migrated_retry.returncode == 3
    assert "retaining queued message" in migrated_retry.stderr
    migrated = json.loads(state.read_text(encoding="utf-8"))
    assert migrated[fp]["message_id"] == old_reader_entry["message_id"]
    assert len(Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.parametrize("status", ["pending", "uncertain"])
def test_v1_event_id_alias_migrates_without_resend_or_uncertain_replay(
    tmp_path: Path, status: str,
) -> None:
    """A real v1 key remains an alias when its event_id predates the v2 journal."""
    from orchestration.coordinator_delivery import canonical_event_id

    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    text = "CI_RED: old receipt"
    legacy = fingerprint("run_test", text)
    old_event = event_id("task-old", "CI_RED", "2", "old-hash")
    fallback = tmp_path / "fallback.md"
    fallback.write_text("saved receipt\n", encoding="utf-8")
    state.write_text(json.dumps({legacy: {
        "event_id": old_event, "status": status, "message_id": "msg_old",
        "fallback": str(fallback), "attempts": 1,
    }}), encoding="utf-8")
    binding = ("--repo", "/repo/demo", "--task", "task-old", "--event-type", "CI_RED",
               "--attempt", "2", "--sha", "d" * 40, "--fingerprint", "new-hash",
               "--result-hash", "old-hash")
    proc = run_script(state, env, text, extra=binding)
    assert proc.returncode == 3
    assert "no duplicate send" in proc.stderr or "no repeat" in proc.stderr
    stored = json.loads(state.read_text(encoding="utf-8"))
    canonical = canonical_event_id("/repo/demo", "task-old", "CI_RED", "2",
                                   "d" * 40, "new-hash")
    assert stored[canonical]["status"] == status
    assert stored[legacy]["event_id"] == canonical
    assert stored[old_event]["event_id"] == canonical
    assert not Path(env["FAKE_SEND_LOG"]).exists()


def test_v1_entry_stored_only_under_its_event_id_is_migrated(tmp_path: Path) -> None:
    from orchestration.coordinator_delivery import canonical_event_id

    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    text = "CI_RED: v1 event key"
    old_event = event_id("task-old-key", "CI_RED", "2", "old-hash")
    legacy = fingerprint("run_test", text)
    fallback = tmp_path / "fallback-old-key.md"
    fallback.write_text("old queued receipt\n", encoding="utf-8")
    state.write_text(json.dumps({old_event: {
        "event_id": old_event, "status": "pending", "message_id": "msg_v1",
        "fallback": str(fallback), "attempts": 1,
    }}), encoding="utf-8")
    binding = ("--repo", "/repo/demo", "--task", "task-old-key", "--event-type", "CI_RED",
               "--attempt", "2", "--sha", "d" * 40, "--fingerprint", "new-hash",
               "--result-hash", "old-hash")

    proc = run_script(state, env, text, extra=binding)

    assert proc.returncode == 3
    assert "no duplicate send" in proc.stderr
    stored = json.loads(state.read_text(encoding="utf-8"))
    canonical = canonical_event_id("/repo/demo", "task-old-key", "CI_RED", "2",
                                   "d" * 40, "new-hash")
    assert stored[canonical]["message_id"] == "msg_v1"
    assert stored[old_event]["event_id"] == canonical
    assert stored[legacy]["event_id"] == canonical
    assert not Path(env["FAKE_SEND_LOG"]).exists()


def test_v2_alias_state_is_not_reused_when_identity_changes(tmp_path: Path) -> None:
    from orchestration.coordinator_delivery import canonical_event_id

    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    text = "CI_RED: same run and text"
    legacy = fingerprint("run_test", text)
    old_identity = {"repo": "/repo/demo", "task": "task-same", "type": "CI_RED",
                    "attempt": "2", "sha": "a" * 40, "fingerprint": "old-fp"}
    old_event = canonical_event_id(**{
        "repo": old_identity["repo"], "task": old_identity["task"],
        "transition": old_identity["type"], "attempt": old_identity["attempt"],
        "sha": old_identity["sha"], "fingerprint_value": old_identity["fingerprint"],
    })
    state.write_text(json.dumps({legacy: {
        "event_id": old_event, "identity": old_identity, "aliases": [legacy],
        "status": "acknowledged", "message_id": "msg_old", "notified": True,
    }, old_event: {
        "event_id": old_event, "identity": old_identity, "aliases": [legacy],
        "status": "acknowledged", "message_id": "msg_old", "notified": True,
    }}), encoding="utf-8")
    binding = ("--repo", "/repo/demo", "--task", "task-same", "--event-type", "CI_RED",
               "--attempt", "2", "--sha", "b" * 40, "--fingerprint", "new-fp")

    proc = run_script(state, env, text, extra=binding)

    assert proc.returncode == 3  # queued but not yet acknowledged by the consumer
    assert "SUPPRESSED" not in proc.stderr
    assert Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").count("\n") == 1
    stored = json.loads(state.read_text(encoding="utf-8"))
    current = canonical_event_id("/repo/demo", "task-same", "CI_RED", "2",
                                 "b" * 40, "new-fp")
    assert stored[current]["identity"]["sha"] == "b" * 40


def test_v2_uncertain_send_never_retries_without_absence_proof(tmp_path: Path) -> None:
    from orchestration.coordinator_delivery import canonical_event_id
    env, fake = make_env(tmp_path)
    env["FAKE_SEND_OK"] = "0"
    state = tmp_path / "state.json"
    binding = ("--repo", "/repo/demo", "--task", "task_8",
               "--event-type", "ASK", "--attempt", "1",
               "--fingerprint", "fp-ask")
    first = run_script(state, env, "Вопрос координатору", extra=binding)
    assert first.returncode == 3
    stored = json.loads(state.read_text(encoding="utf-8"))
    fp = canonical_event_id("/repo/demo", "task_8", "ASK", "1", "", "fp-ask")
    assert stored[fp]["status"] == "uncertain"
    second = run_script(state, env, "Вопрос координатору", extra=binding)
    assert second.returncode == 3 and "UNCERTAIN" in second.stderr
    assert len(Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()) == 1

    absent = subprocess.run(
        [sys.executable, str(SCRIPT), "--confirm-absent", fp, "--state-file", str(state)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert absent.returncode == 0
    run_script(state, env, "Вопрос координатору", extra=binding)
    assert len(Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()) == 2
    retry = run_script(state, env, "Вопрос координатору", extra=binding)
    assert retry.returncode == 3 and "UNCERTAIN" in retry.stderr
    assert len(Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()) == 2


def test_uncertain_without_message_id_survives_rollback_without_resend(
    tmp_path: Path,
) -> None:
    env, _fake = make_env(tmp_path)
    env["FAKE_SEND_OK"] = "0"
    state = tmp_path / "state.json"
    text = "ASK: sender result uncertain"
    binding = ("--repo", "/repo/demo", "--task", "task-rollback-uncertain",
               "--event-type", "ASK", "--attempt", "7", "--sha", "f" * 40,
               "--fingerprint", "uncertain-fp")
    first = run_script(state, env, text, extra=binding)
    assert first.returncode == 3
    initial = json.loads(state.read_text(encoding="utf-8"))
    legacy = fingerprint("run_test", text)
    assert initial[legacy]["status"] == "uncertain"
    assert not initial[legacy].get("message_id")
    assert len(Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()) == 1

    # A legacy reader keeps only its run/text alias and uncertain state.
    state.write_text(json.dumps({legacy: {"status": "uncertain"}}), encoding="utf-8")
    retry = run_script(state, env, text, extra=binding)
    assert retry.returncode == 3
    assert len(Path(env["FAKE_SEND_LOG"]).read_text(encoding="utf-8").splitlines()) == 1
    assert "UNCERTAIN" in retry.stderr


def test_sender_exception_is_uncertain_and_never_replayed(tmp_path: Path, monkeypatch) -> None:
    from argparse import Namespace
    from orchestration import coordinator_delivery as delivery

    state = tmp_path / "state.json"
    args = Namespace(
        run="run_test", coordinator=COORD, worker=WORKER, reviewer=REVIEWER,
        text="ASK: sender died", repo="/repo/demo", task="task-sender-failure",
        event_type="ASK", transition=None, attempt="1", sha="f" * 40,
        fingerprint="sender-fp", result_hash=None, state_file=state, orca_cmd=[],
    )
    monkeypatch.setattr(delivery, "fetch_run_handle", lambda _args: COORD)
    calls = []

    def failed_send(*_args):
        calls.append("send")
        raise OSError("simulated sender crash")

    monkeypatch.setattr(delivery, "queue_send", failed_send)
    lock_path = state.with_suffix(".lock")
    assert delivery._deliver(args, lock_path) == 3
    assert delivery._deliver(args, lock_path) == 3
    assert calls == ["send"]
    assert any(row.get("status") == "uncertain" for row in
               json.loads(state.read_text(encoding="utf-8")).values()
               if isinstance(row, dict))


def test_uncertain_event_can_be_completed_by_exact_response_artifact(tmp_path: Path) -> None:
    from orchestration.coordinator_delivery import canonical_event_id

    env, _fake = make_env(tmp_path)
    env["FAKE_SEND_OK"] = "0"
    state = tmp_path / "state.json"
    identity = ("/repo/demo", "task-uncertain", "ASK", "5", "d" * 40, "answer-fp")
    fp = canonical_event_id(*identity)
    binding = ("--repo", identity[0], "--task", identity[1], "--event-type", identity[2],
               "--attempt", identity[3], "--sha", identity[4], "--fingerprint", identity[5])
    assert run_script(state, env, "Question", extra=binding).returncode == 3
    assert json.loads(state.read_text(encoding="utf-8"))[fp]["status"] == "uncertain"
    artifact = tmp_path / "ASK_5.md"
    artifact.write_text(
        f"event_id: {fp}\nattempt: 5\nfingerprint: answer-fp\nrepo: /repo/demo\n"
        f"task: task-uncertain\nsha: {'d' * 40}\n\nanswer\n", encoding="utf-8",
    )
    ack = subprocess.run(
        [sys.executable, str(SCRIPT), "--ack-artifact", str(artifact), "--state-file", str(state)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert ack.returncode == 0
    done = json.loads(state.read_text(encoding="utf-8"))[fp]
    assert done["status"] == "acknowledged" and done["done"] is True


def test_ack_by_alias_updates_canonical_entry(tmp_path: Path) -> None:
    from orchestration.coordinator_delivery import canonical_event_id

    env, _fake = make_env(tmp_path)
    state = tmp_path / "state.json"
    text = "ASK: please decide"
    binding = ("--repo", "/repo/demo", "--task", "task-alias", "--event-type", "ASK",
               "--attempt", "2", "--sha", "e" * 40, "--fingerprint", "ask-fp")
    assert run_script(state, env, text, extra=binding).returncode == 3
    canonical = canonical_event_id("/repo/demo", "task-alias", "ASK", "2", "e" * 40, "ask-fp")
    legacy = fingerprint("run_test", text)
    ack = subprocess.run(
        [sys.executable, str(SCRIPT), "--ack", legacy, "--state-file", str(state)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert ack.returncode == 0
    stored = json.loads(state.read_text(encoding="utf-8"))
    assert stored[canonical]["status"] == "acknowledged"
    assert stored[canonical]["notified"] is True
    assert stored[legacy]["event_id"] == canonical
    retry = run_script(state, env, text, extra=binding)
    assert retry.returncode == 0 and "SUPPRESSED" in retry.stderr
