"""Советы: запись kind: council/council_revoked, отложенная оценка, разрез stats.

Офлайн: вымышленный roster, временное хранилище оценок, часы — через now/verdict_of;
без gh, живых заданий и сети (фикстуры env/fake_pi/scores_file — из test_hw_scores.py).
"""

import fcntl
import io
import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402
from test_hw_scores import env, fake_pi, scores_file  # noqa: E402, F401

NOW = 1_800_000_000.0
DAY = 86_400
HOUR = 3600.0

# Свой маршрут — агент без блока hw_run (модель в свободной форме launch), и агент с длинным
# id для расчёта предельной длины строки записи.
OWN_ROUTES = (
    "  - id: sage\n"
    "    can: [orchestrator]\n"
    "    cost: expensive\n"
    "    launch: codex --model sage-x-free-form\n"
    f"  - id: {'a' * 64}\n"
    "    can: [orchestrator]\n"
    "    cost: expensive\n"
    "    launch: codex --model long-id-agent\n"
)


@pytest.fixture
def council_env(env):
    """env + свой маршрут: запись совета допускает агентов и с hw_run, и без блока."""
    roster = Path(os.environ["HW_RUN_ROSTER"])
    text = roster.read_text(encoding="utf-8")
    roster.write_text(text.replace("models:\n", "models:\n" + OWN_ROUTES, 1), encoding="utf-8")
    return env


def doc(**over) -> dict:
    body = {
        "council_id": "c-1",
        "task_ids": ["t-100"],
        "question_sha256": "a" * 64,
        "decision": "правка отдельным файлом",
        "chairman": "sage",
        "chairman_elapsed_s": 600.5,
        "chairman_tokens": 9100,
        "chairman_tokens_source": "reported",
        "elapsed_s": 5400.5,
        "repo": "hw",
        "members": [
            {"agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
             "elapsed_s": 180.2, "tokens": 4200, "tokens_source": "reported", "grade": 4},
            {"agent": "deepseek-worker", "model": "deepseek-flash", "effort": None,
             "elapsed_s": None, "tokens": None, "tokens_source": None, "grade": 5},
        ],
    }
    body.update(over)
    return body


def write_doc(tmp_path: Path, payload) -> str:
    path = tmp_path / "council.input"
    if isinstance(payload, bytes):
        path.write_bytes(payload)
    else:
        path.write_text(payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
                        encoding="utf-8")
    return str(path)


def store_bytes() -> bytes:
    return scores_file().read_bytes() if scores_file().exists() else b""


def run_cli(args, capsys):
    code = hw_run.main(args)
    return code, capsys.readouterr().out


def refuse_record(council_env, tmp_path, capsys, payload, why: str):
    before = store_bytes()
    code, out = run_cli(["council", "record", write_doc(tmp_path, payload)], capsys)
    assert code == 2, out
    assert "refused" in out, out
    assert why in out, out
    assert store_bytes() == before  # байт-в-байт прежний файл


def run_record(job_id: str, ts: float, **over) -> dict:
    record = {"ts": ts, "kind": "run", "job_id": job_id, "agent": "glm-worker",
              "model": "glm-5.3-flash", "effort": "high", "task_type": "code",
              "work_kind": "council", "task_mode": "implementation", "status": "ok",
              "effort_match": True, "elapsed_s": 180.2, "tokens": 4200,
              "tokens_source": "reported"}
    record.update(over)
    return record


def job_id_at(epoch: float, serial: str = "a1b2c3") -> str:
    """id задания со стартом в имени — его читает _job_epoch для порядка кругов."""
    return "job-" + datetime.fromtimestamp(epoch).strftime("%Y%m%dT%H%M%S") + f"-{serial}"


def feature_run(epoch: float, task_id: str = "t-100", serial: str = "a1b2c3") -> dict:
    """run-запись задания-правки: старт и в имени, и в ts записи."""
    return {"ts": epoch, "kind": "run", "job_id": job_id_at(epoch, serial), "task_id": task_id,
            "agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
            "task_type": "code", "work_kind": "feature", "task_mode": "implementation",
            "status": "ok"}


def scoring() -> dict:
    return {**hw_scores.DEFAULT_SCORING, "target_shares": {}, "ladder": {}, "fallback": {},
            "council_hold_days": 14}


# --- форма входа: отказ с кодом 2, файл хранилища байт-в-байт прежний ---------------------------


def test_refuses_input_that_is_not_one_json_object(council_env, tmp_path, capsys):
    for payload, why in [("[]", "не JSON-объект"), ("42", "не JSON-объект"),
                         ('{"council_id": 1', "не один JSON-объект"),
                         (b"\xff\xfe{}", "не UTF-8")]:
        refuse_record(council_env, tmp_path, capsys, payload, why)


def test_refuses_input_bigger_than_16k_and_non_regular_file(council_env, tmp_path, capsys):
    refuse_record(council_env, tmp_path, capsys, "x" * (hw_scores.COUNCIL_INPUT_LIMIT_BYTES + 10),
                  "too big")
    fifo = tmp_path / "council.fifo"
    os.mkfifo(fifo)
    before = store_bytes()
    code, out = run_cli(["council", "record", str(fifo)], capsys)
    assert code == 2 and "refused" in out
    assert store_bytes() == before


def test_refuses_bad_council_id_and_unknown_fields(council_env, tmp_path, capsys):
    for cid in ("-bad", "a b", "", "x" * 65):
        refuse_record(council_env, tmp_path, capsys, doc(council_id=cid), "council_id")
    refuse_record(council_env, tmp_path, capsys, {**doc(), "ts": 1.0}, "ts")
    refuse_record(council_env, tmp_path, capsys, {**doc(), "question": "текст"}, "question")


def test_refuses_bad_task_ids(council_env, tmp_path, capsys):
    for tasks, why in [([], "1–8"), ([str(i) for i in range(9)], "1–8"),
                       (["t-100", "t-100"], "повторяются"), (["a b"], "task_ids"),
                       (["x" * 81], "task_ids")]:
        refuse_record(council_env, tmp_path, capsys, doc(task_ids=tasks), why)


def test_refuses_bad_question_and_decision(council_env, tmp_path, capsys):
    refuse_record(council_env, tmp_path, capsys, doc(question_sha256="A" * 64), "question_sha256")
    refuse_record(council_env, tmp_path, capsys, doc(question_sha256="a" * 63), "question_sha256")
    refuse_record(council_env, tmp_path, capsys, doc(decision="р" * 121), "decision")
    refuse_record(council_env, tmp_path, capsys, doc(decision="строка\nс переносом"), "decision")


def test_refuses_chairman_outside_roster_or_inside_composition(council_env, tmp_path, capsys):
    refuse_record(council_env, tmp_path, capsys, doc(chairman="ghost"), "chairman")
    refuse_record(council_env, tmp_path, capsys, doc(chairman="glm-worker"),
                  "не входит в состав")


def test_refuses_wrong_member_count_and_duplicate_pair(council_env, tmp_path, capsys):
    one = doc()["members"][:1]
    refuse_record(council_env, tmp_path, capsys, doc(members=one), "2–8")
    nine = [dict(doc()["members"][0]) for _ in range(9)]
    refuse_record(council_env, tmp_path, capsys, doc(members=nine), "2–8")
    pair = doc()["members"][:1] * 2
    refuse_record(council_env, tmp_path, capsys, doc(members=pair), "повторяется")


def test_refuses_member_agent_model_effort_outside_roster(council_env, tmp_path, capsys):
    members = doc()["members"]
    refuse_record(council_env, tmp_path, capsys,
                  doc(members=[members[0], {**members[1], "agent": "ghost"}]), "members[1].agent")
    refuse_record(council_env, tmp_path, capsys,
                  doc(members=[{**members[0], "model": "gpt-6.1-terra"}, members[1]]),
                  "members[0].model")
    refuse_record(council_env, tmp_path, capsys,
                  doc(members=[members[0],
                               {"agent": "terra-worker", "model": "gpt-6.1-terra",
                                "effort": "ultra", "grade": 5}]),
                  "members[1].effort")
    refuse_record(council_env, tmp_path, capsys,
                  doc(members=[members[0],
                               {"agent": "sage", "model": "m with space", "grade": 5}]),
                  "members[1].model")


def test_refuses_bad_grade_tokens_source_and_grade_null_with_numbers(council_env, tmp_path, capsys):
    members = doc()["members"]
    for grade in (0, 6, 4.5, "4", True):
        refuse_record(council_env, tmp_path, capsys,
                      doc(members=[{**members[0], "grade": grade}, members[1]]), "grade")
    refuse_record(council_env, tmp_path, capsys,
                  doc(members=[{**members[0], "tokens_source": "guessed"}, members[1]]),
                  "tokens_source")
    refuse_record(council_env, tmp_path, capsys,
                  doc(members=[{**members[0], "grade": None}, members[1]]), "grade")
    refuse_record(council_env, tmp_path, capsys,
                  doc(members=[{**members[0], "grade": None, "tokens": None}, members[1]]),
                  "grade")


def test_refuses_job_id_member_with_extra_fields_or_unknown_run(council_env, tmp_path, capsys):
    members = doc()["members"]
    ghost = "job-20260101T000000-000001"
    refuse_record(council_env, tmp_path, capsys,
                  doc(members=[{"job_id": ghost, "grade": 4}, members[1]]), "нет записи")
    refuse_record(council_env, tmp_path, capsys,
                  doc(members=[{"job_id": ghost, "grade": 4, "agent": "glm-worker"}, members[1]]),
                  "job_id")
    hw_scores.append_record(run_record(ghost, 1000.0, status="failed"))
    refuse_record(council_env, tmp_path, capsys,
                  doc(members=[{"job_id": ghost, "grade": 4}, members[1]]), "не успешен")
    hw_scores.append_record(run_record(ghost, 1000.0, work_kind="feature"))
    refuse_record(council_env, tmp_path, capsys,
                  doc(members=[{"job_id": ghost, "grade": 4}, members[1]]), "не вида council")
    hw_scores.append_record(run_record(ghost, 1000.0, task_id="t-100"))
    refuse_record(council_env, tmp_path, capsys,
                  doc(members=[{"job_id": ghost, "grade": 4}, members[1]]), "есть задача")


def test_refuses_serialized_line_longer_than_4k(council_env, tmp_path, capsys):
    long_id = "a" * 64
    members = [{"agent": long_id, "model": f"{i}" + "m" * 95, "effort": "e" * 96,
                "elapsed_s": 2592000.0, "tokens": 999999999, "tokens_source": "reported",
                "grade": 5} for i in range(8)]
    big = doc(council_id="c" + "1" * 63, task_ids=[f"{i}" + "t" * 79 for i in range(8)],
              decision="р" * 120, repo="r" * 256, members=members)
    payload = json.dumps(big, ensure_ascii=False)
    assert len(payload.encode("utf-8")) > hw_scores.LINE_LIMIT_BYTES  # вход длиннее предела
    refuse_record(council_env, tmp_path, capsys, big, "4 КБ")


def test_duplicate_council_id_refused_and_nothing_written(council_env, tmp_path, capsys):
    code, out = run_cli(["council", "record", write_doc(tmp_path, doc())], capsys)
    assert code == 0, out
    between = store_bytes()
    code, out = run_cli(["council", "record", write_doc(tmp_path, doc(council_id="c-1"))], capsys)
    assert code == 2 and "уже есть" in out
    assert store_bytes() == between  # дубль не дописан


# --- запись принята: stdout JSON, ключ и числа из run-записи job_id ------------------------------


def test_record_accepted_prints_record_and_sets_ts_kind(council_env, tmp_path, capsys):
    code, out = run_cli(["council", "record", write_doc(tmp_path, doc())], capsys)
    assert code == 0, out
    printed = json.loads(out)
    assert printed["kind"] == "council" and isinstance(printed["ts"], float)
    stored = [r for r in hw_scores.read_records() if r.get("kind") == "council"]
    assert len(stored) == 1 and stored[0] == printed  # на stdout — записанная запись


def test_record_from_stdin(council_env, capsys, monkeypatch):
    payload = json.dumps(doc(council_id="c-stdin"), ensure_ascii=False).encode("utf-8")

    class FakeStdin:
        buffer = io.BytesIO(payload)

    monkeypatch.setattr(sys, "stdin", FakeStdin())
    code, out = run_cli(["council", "record", "-"], capsys)
    assert code == 0, out
    assert json.loads(out)["council_id"] == "c-stdin"


def test_job_id_member_expanded_from_council_run(council_env, tmp_path, capsys):
    ghost = "job-20261101T120000-abc123"
    hw_scores.append_record(run_record(ghost, 1000.0))
    members = [{"job_id": ghost, "grade": 4}, doc()["members"][1]]
    code, out = run_cli(["council", "record", write_doc(tmp_path, doc(members=members))], capsys)
    assert code == 0, out
    stored = [r for r in hw_scores.read_records() if r.get("kind") == "council"][0]
    assert stored["members"][0] == {"agent": "glm-worker", "model": "glm-5.3-flash",
                                    "effort": "high", "elapsed_s": 180.2, "tokens": 4200,
                                    "tokens_source": "reported", "grade": 4, "job_id": ghost}


def test_whole_journal_is_checked_for_duplicate_not_the_stats_tail(council_env, monkeypatch):
    """Журнал длиннее хвоста чтения stats: дубль council_id видит только полное чтение
    под блокировкой (whole=True) — хвост бы совет отрезал и дописал второй."""
    monkeypatch.setattr(hw_scores, "STORE_LIMIT_BYTES", 4096)
    hw_scores.record_council(doc(), now=1000.0)
    pad = {"ts": 1001.0, "kind": "run", "agent": "glm-worker", "model": "glm-5.3-flash",
           "task_type": "code", "status": "ok", "pad": "x" * 2000}
    for _ in range(6):
        hw_scores.append_record(pad)
    raw = scores_file().read_bytes()
    assert raw.index(b'"council"') < len(raw) - 4096  # совет уходит из хвоста чтения stats
    with pytest.raises(hw_scores.ScoresError, match="уже есть"):
        hw_scores.record_council(doc(), now=1002.0)
    assert sum(1 for line in raw.splitlines() if b'"kind": "council"' in line) == 1


def test_second_writer_waits_for_lock_then_writes_once(council_env):
    hw_scores.record_council(doc(council_id="c-lock"), now=1000.0)
    fd = os.open(scores_file(), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        result = {}

        def writer():
            try:
                hw_scores.record_council(doc(council_id="c-lock"), now=1001.0)
                result["done"] = True
            except Exception as exc:  # noqa: BLE001 — фиксируем любой исход потока
                result["error"] = exc

        thread = threading.Thread(target=writer)
        thread.start()
        time.sleep(3.0)  # дольше LOCK_WAIT_S: писатель отказал, дубль не дописан
        assert isinstance(result.get("error"), hw_scores.ScoresError) and "done" not in result
        fcntl.flock(fd, fcntl.LOCK_UN)
        thread.join(20)
    finally:
        os.close(fd)
    assert sum(1 for r in hw_scores.read_records()
               if r.get("kind") == "council" and r.get("council_id") == "c-lock") == 1


# --- отмена решения -----------------------------------------------------------------------------


def test_revoke_copies_repo_and_refuses_repeat_or_unknown(council_env, capsys, tmp_path):
    run_cli(["council", "record", write_doc(tmp_path, doc())], capsys)
    code, out = run_cli(["council", "revoke", "c-1", "--reason", "план поменялся"], capsys)
    assert code == 0, out
    printed = json.loads(out)
    assert printed["kind"] == "council_revoked" and printed["repo"] == "hw"
    assert printed["reason"] == "план поменялся"
    between = store_bytes()
    code, out = run_cli(["council", "revoke", "c-1", "--reason", "ещё раз"], capsys)
    assert code == 2 and "уже отменено" in out
    assert store_bytes() == between
    code, out = run_cli(["council", "revoke", "ghost", "--reason", "нечего"], capsys)
    assert code == 2 and "нет в хранилище" in out


def test_revoke_requires_reason(council_env, capsys):
    with pytest.raises(SystemExit):
        hw_run.main(["council", "revoke", "c-1"])
    capsys.readouterr()


def test_revoke_refuses_empty_or_control_reason(council_env, capsys, tmp_path):
    run_cli(["council", "record", write_doc(tmp_path, doc())], capsys)
    for reason in ("", "строка\nс переносом", "р" * 257):
        before = store_bytes()
        code, out = run_cli(["council", "revoke", "c-1", "--reason", reason], capsys)
        assert code == 2 and "refused" in out
        assert store_bytes() == before


# --- отложенная оценка: состояния на фиксированных часах ----------------------------------------


def state_of(**kwargs) -> dict:
    records = kwargs.pop("records")
    data = hw_scores.compute_stats(records, scoring(), now=NOW,
                                   verdict_of=kwargs.pop("verdict_of", None))
    return data["councils"]


def test_state_is_early_before_hold_deadline(council_env):
    hw_scores.record_council(doc(), now=NOW - 13 * DAY)
    councils = state_of(records=hw_scores.read_records())
    assert councils["n"] == 1 and councils["hold_days"] == 14
    assert councils["items"][0]["state"] == "early"
    assert councils["states"] == {"early": 1}


def test_state_accepted_from_pr_merge_and_returned_from_review(council_env):
    ts = NOW - 20 * DAY
    hw_scores.record_council(doc(council_id="c-acc", task_ids=["t-201"]), now=ts)
    hw_scores.record_council(doc(council_id="c-ret", task_ids=["t-202"]), now=ts + HOUR)
    hw_scores.append_record(feature_run(ts + DAY, task_id="t-201", serial="a1b2c3"))
    hw_scores.append_record(feature_run(ts + DAY, task_id="t-202", serial="b2c3d4"))
    verdicts = {job_id_at(ts + DAY, "a1b2c3"): {"verdict": "accept", "source": "pr_merge"},
                job_id_at(ts + DAY, "b2c3d4"): {"verdict": "return", "source": "review"}}
    councils = state_of(records=hw_scores.read_records(), verdict_of=verdicts.get)
    by_id = {item["council_id"]: item for item in councils["items"]}
    assert by_id["c-acc"]["state"] == "accepted"  # pr_merge — решение круга
    assert by_id["c-acc"]["related"] == {"jobs": 1, "accepts": 1, "returns": 0, "waiting": 0}
    assert by_id["c-ret"]["state"] == "returned"  # возврат даёт только ревью и ручной score
    assert by_id["c-ret"]["related"] == {"jobs": 1, "accepts": 0, "returns": 1, "waiting": 0}
    assert [item["council_id"] for item in councils["items"]] == ["c-ret", "c-acc"]  # новые выше


def test_state_no_verdicts_distinguishes_no_work_from_waiting(council_env):
    ts = NOW - 20 * DAY
    hw_scores.record_council(doc(council_id="c-empty", task_ids=["t-201"]), now=ts)
    hw_scores.record_council(doc(council_id="c-wait", task_ids=["t-202"]), now=ts + HOUR)
    hw_scores.append_record(feature_run(ts + DAY, task_id="t-202"))
    councils = state_of(records=hw_scores.read_records(), verdict_of=lambda job: None)
    by_id = {item["council_id"]: item for item in councils["items"]}
    assert by_id["c-empty"]["state"] == "no_verdicts"
    assert by_id["c-empty"]["related"] == {"jobs": 0, "accepts": 0, "returns": 0, "waiting": 0}
    assert by_id["c-wait"]["state"] == "no_verdicts"
    assert by_id["c-wait"]["related"]["waiting"] == 1


def test_revoked_wins_even_before_deadline(council_env):
    hw_scores.record_council(doc(), now=NOW - 13 * DAY)
    hw_scores.revoke_council("c-1", "поменялся план", now=NOW - DAY)
    councils = state_of(records=hw_scores.read_records())
    item = councils["items"][0]
    assert item["state"] == "revoked" and item["revoked_ts"] == NOW - DAY


def test_later_council_with_same_tasks_cuts_the_window(council_env):
    first = NOW - 40 * DAY  # оба совета старше срока: состояния считаются, не «рано»
    hw_scores.record_council(doc(council_id="c-first"), now=first)
    hw_scores.record_council(doc(council_id="c-second"), now=first + 10 * DAY)
    # старт после второго совета: первому совету не относится, второму — да
    hw_scores.append_record(feature_run(first + 15 * DAY, serial="a1b2c3"))
    # старт между советами: относится первому
    hw_scores.append_record(feature_run(first + 5 * DAY, serial="b2c3d4"))
    verdicts = {job_id_at(first + 15 * DAY, "a1b2c3"): {"verdict": "accept", "source": "pr_merge"}}
    councils = state_of(records=hw_scores.read_records(), verdict_of=verdicts.get)
    by_id = {item["council_id"]: item for item in councils["items"]}
    assert by_id["c-first"]["related"] == {"jobs": 1, "accepts": 0, "returns": 0, "waiting": 1}
    assert by_id["c-second"]["related"] == {"jobs": 1, "accepts": 1, "returns": 0, "waiting": 0}
    assert by_id["c-second"]["state"] == "accepted"
    assert by_id["c-first"]["state"] == "no_verdicts"


def test_rounds_ordered_by_job_start_last_decision_wins(council_env):
    ts = NOW - 20 * DAY
    hw_scores.record_council(doc(), now=ts)
    hw_scores.append_record(feature_run(ts + DAY, serial="a1b2c3"))
    hw_scores.append_record(feature_run(ts + 2 * DAY, serial="b2c3d4"))
    verdicts = {job_id_at(ts + DAY, "a1b2c3"): {"verdict": "return", "source": "review"},
                job_id_at(ts + 2 * DAY, "b2c3d4"): {"verdict": "accept", "source": "review"}}
    councils = state_of(records=hw_scores.read_records(), verdict_of=verdicts.get)
    item = councils["items"][0]
    assert item["state"] == "accepted"  # последнее решение круга задачи — accept
    assert item["related"] == {"jobs": 2, "accepts": 1, "returns": 1, "waiting": 0}
    verdicts = {job_id_at(ts + DAY, "a1b2c3"): {"verdict": "accept", "source": "review"},
                job_id_at(ts + 2 * DAY, "b2c3d4"): {"verdict": "return", "source": "review"}}
    assert state_of(records=hw_scores.read_records(), verdict_of=verdicts.get)["items"][0]["state"] == "returned"


def test_return_in_any_task_folds_to_returned(council_env):
    ts = NOW - 20 * DAY
    hw_scores.record_council(doc(task_ids=["t-099", "t-100"]), now=ts)
    hw_scores.append_record(feature_run(ts + DAY, task_id="t-099", serial="a1b2c3"))
    hw_scores.append_record(feature_run(ts + 2 * DAY, task_id="t-100", serial="b2c3d4"))
    verdicts = {job_id_at(ts + DAY, "a1b2c3"): {"verdict": "accept", "source": "review"},
                job_id_at(ts + 2 * DAY, "b2c3d4"): {"verdict": "return", "source": "review"}}
    item = state_of(records=hw_scores.read_records(), verdict_of=verdicts.get)["items"][0]
    assert item["state"] == "returned"
    assert item["related"] == {"jobs": 2, "accepts": 1, "returns": 1, "waiting": 0}


def test_pr_sequence_is_not_a_decision_but_pr_merge_is(council_env):
    job_id = "job-20261019T120000-a1b2c3"
    records = [{"ts": 1.0, "kind": "verdict", "job_id": job_id, "verdict": "return",
                "source": "pr_sequence", "repo": "hw", "agent": "glm-worker",
                "model": "glm-5.3-flash", "effort": "high", "task_type": "code",
                "work_kind": "feature"}]
    assert hw_scores._round_verdict(job_id, records) is None
    records.append({**records[0], "verdict": "accept", "source": "pr_merge"})
    assert hw_scores._round_verdict(job_id, records)["source"] == "pr_merge"


# --- разрез stats -------------------------------------------------------------------------------


def test_stats_json_section_layout(council_env):
    hw_scores.record_council(doc(), now=time.time() - DAY)
    data = hw_scores.cmd_stats(as_json=True)
    councils = data["councils"]
    assert councils["n"] == 1 and councils["hold_days"] == 14
    assert councils["states"] == {"early": 1}
    item = councils["items"][0]
    assert item["council_id"] == "c-1" and item["state"] == "early"
    assert item["composition"] == "deepseek-worker/deepseek-flash+glm-worker/glm-5.3-flash"
    assert item["tokens"] == 4200 + 9100 and item["tokens_partial"] is True  # один null среди токенов
    assert item["elapsed_s"] == 5400.5
    assert item["task_ids"] == ["t-100"]
    assert "decision" not in item and "question_sha256" not in item
    comp = councils["by_composition"][0]
    assert comp["n"] == 1 and comp["mean_grade"] == 4.5 and comp["tokens_partial"] is True
    assert comp["sum_tokens"] == 13300 and comp["states"] == {"early": 1}
    members = {row["agent"]: row for row in councils["by_member"]}
    assert members["glm-worker"]["cost"] == "cheap"  # стоимость — из roster на момент чтения
    assert members["glm-worker"]["median_elapsed_s"] == 180.2
    assert members["glm-worker"]["median_tokens"] == 4200
    assert members["glm-worker"]["mean_grade"] == 4.0
    assert members["deepseek-worker"]["mean_grade"] == 5.0
    assert data["keys"] == [] and data["kinds"] == []  # запись совета вне таблиц связок и видов


def test_stats_text_section_printed(council_env, capsys):
    hw_scores.record_council(doc(), now=time.time())
    hw_scores.cmd_stats()
    text = capsys.readouterr().out
    assert "советы (оценка через 14 дн.)" in text
    assert "по составам" in text and "по участникам" in text and "по советам" in text
    assert "рано" in text and "deepseek-worker/deepseek-flash+glm-worker/glm-5.3-flash" in text


def test_stats_repo_filter_and_revoked_state(council_env, capsys, tmp_path):
    hw_scores.record_council(doc(repo="hw"), now=time.time())
    assert hw_scores.cmd_stats(repo="hw", as_json=True)["councils"]["n"] == 1
    assert hw_scores.cmd_stats(repo="other", as_json=True)["councils"] is None
    hw_scores.record_council(doc(council_id="c-norepo", repo=None), now=time.time())
    assert hw_scores.cmd_stats(repo="other", as_json=True)["councils"] is None
    hw_scores.revoke_council("c-1", "план поменялся")
    data = hw_scores.cmd_stats(repo="hw", as_json=True)["councils"]
    assert data["items"][0]["state"] == "revoked"  # отмена с repo видна под фильтром


def test_revoked_council_excluded_from_composition_and_member_aggregates(council_env):
    """Отменённый совет: в items и states остаётся, в by_composition и by_member
    не входит — медиана токенов участника считается по действующим советам."""
    member = {"agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
              "elapsed_s": 1.0, "tokens": 375774, "tokens_source": "reported", "grade": 1}
    other = doc()["members"][1]
    ts = NOW - 20 * DAY  # оба совета старше срока оценки: состояния считаются, не «рано»
    hw_scores.record_council(doc(council_id="c-1", members=[member, other]), now=ts)
    hw_scores.record_council(doc(council_id="c-2", members=[{**member, "tokens": 69982, "grade": 5}, other]),
                             now=ts + HOUR)
    hw_scores.revoke_council("c-1", "поменялся план", now=NOW - DAY)
    councils = state_of(records=hw_scores.read_records())
    assert len(councils["items"]) == 2
    by_id = {item["council_id"]: item for item in councils["items"]}
    assert by_id["c-1"]["state"] == "revoked" and by_id["c-1"]["revoked_ts"] == NOW - DAY
    assert councils["states"]["revoked"] == 1
    comp = councils["by_composition"]
    assert len(comp) == 1 and comp[0]["n"] == 1 and comp[0]["states"] == {"no_verdicts": 1}
    assert comp[0]["mean_grade"] == 5.0  # оценка отменённого совета не входит
    glm = [row for row in councils["by_member"] if row["agent"] == "glm-worker"][0]
    assert glm["n"] == 1 and glm["median_tokens"] == 69982 and glm["mean_grade"] == 5.0
    deepseek = [row for row in councils["by_member"] if row["agent"] == "deepseek-worker"][0]
    assert deepseek["n"] == 1  # отмена совета c-1 у участника тоже не учтена


def test_all_revoked_councils_leave_empty_aggregates_and_text_prints(council_env, capsys):
    """Все советы состава отменены: состава нет в by_composition, участника нет в by_member,
    текстовый stats печатается без исключения."""
    hw_scores.record_council(doc(), now=time.time() - DAY)
    hw_scores.revoke_council("c-1", "поменялся план")
    councils = state_of(records=hw_scores.read_records())
    assert councils["states"] == {"revoked": 1}
    assert councils["by_composition"] == [] and councils["by_member"] == []
    hw_scores.cmd_stats()  # пустые агрегаты не роняют текст
    assert "советы (оценка через 14 дн.)" in capsys.readouterr().out


def test_same_member_with_and_without_effort_does_not_break_stats(council_env):
    """Один агент/модель в двух советах — с effort и с null: stats сортирует строки участников
    без TypeError (заметка ревью)."""
    member = {"agent": "glm-worker", "model": "glm-5.3-flash", "elapsed_s": 1.0, "tokens": 10,
              "tokens_source": "reported", "grade": 4}
    other = doc()["members"][1]
    hw_scores.record_council(doc(council_id="c-1", members=[{**member, "effort": "high"}, other]),
                             now=time.time() - DAY)
    hw_scores.record_council(doc(council_id="c-2", members=[{**member, "effort": None}, other]),
                             now=time.time() - DAY)
    rows = hw_scores.cmd_stats(as_json=True)["councils"]["by_member"]
    glm = [row for row in rows if row["agent"] == "glm-worker"]
    assert sorted((row["effort"] is None) for row in glm) == [False, True]


def test_council_runs_stay_out_of_kits_section(council_env):
    """Ответы участников совета — не запуски комплекта: разрез kits их не считает (заметка ревью)."""
    hw_scores.append_record(run_record("job-20261101T120000-a1b2c3", 1000.0, kit="bare"))
    hw_scores.append_record(feature_run(1001.0) | {"kit": "full"})
    data = hw_scores.compute_stats(hw_scores.read_records(), scoring(), now=NOW)
    assert data["kits"] == [{"kit": "full", "runs": 1}]


def test_broken_council_record_does_not_break_stats(council_env):
    scores_file().parent.mkdir(mode=0o700, parents=True, exist_ok=True)  # как хранилище: под umask 022 CI иначе «not private»
    scores_file().touch()
    with scores_file().open("a", encoding="utf-8") as handle:
        handle.write('{"ts": 5, "kind": "council", "council_id": "x", "members": 42}\n')
        handle.write('{"ts": 6, "kind": "council", "members": []}\n')
    assert hw_scores.read_records() == []
    assert hw_scores.cmd_stats(as_json=True)["councils"] is None


# --- вид работы council изолирован от метрик связок --------------------------------------------


def test_council_runs_stay_out_of_combo_metrics_and_report(council_env):
    for index in range(3):
        hw_scores.append_record(run_record(f"job-2026110{index+1}T120000-a1b2c{index}",
                                           1000.0 + index, task_id=None))
    data = hw_scores.compute_stats(hw_scores.read_records(), scoring(), now=NOW)
    assert data["keys"] == [] and data["jobs_without_verdict"] == 0  # даже implementation без вердикта
    assert data["kinds"] == [{"kind": "council", "runs": 3, "low_data": True}]


def test_council_jobs_are_not_reported_or_reconciled(council_env):
    root = Path(os.environ["HW_RUN_JOBS"])
    for epoch, kind, expected in ((NOW, "council", 0), (NOW + DAY, "feature", 1)):
        folder = root / job_id_at(epoch)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "result.json").write_text(json.dumps(
            {"status": "ok", "mode": "implementation", "work_kind": kind, "agent": "glm-worker",
             "model_key": "glm-5.3-flash", "effort": "high", "task_type": "code",
             "elapsed_s": 10.0, "branch": "b", "head_start": "s", "head_end": "e"}),
            encoding="utf-8")
        jobs = hw_scores.collect_job_results(now=NOW + 2 * DAY)
        assert len(jobs) == expected  # задания вида council отчёт и свёртка не видят
