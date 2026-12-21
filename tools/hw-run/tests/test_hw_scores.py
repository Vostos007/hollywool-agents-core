"""Тесты hw_scores: оценки связок «агент + модель + уровень» под тип задачи.

Хранилище и подсказки идут на временном HOME/XDG_STATE_HOME, реестр — вымышленный.
Имена моделей живут только в этой фикстуре и в roster.yaml (в hw_scores.py их нет).
"""

import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402

RUN_FIELDS = (
    "ts", "started_at", "kind", "job_id", "task_id", "repo", "agent", "model", "effort", "effort_source",
    "task_type", "work_kind", "school", "kit", "task_mode", "status", "reason", "rc", "effort_match", "elapsed_s",
    "answer_chars", "tokens", "tokens_source", "tokens_per_s", "preamble_bytes",
)
VERDICT_FIELDS = (
    "ts", "kind", "job_id", "chain", "repo", "agent", "model", "effort",
    "task_type", "work_kind", "school", "verdict", "owner",
)

ROSTER = textwrap.dedent(
    """
    models:
      - id: glm-worker
        can: [worker]
        cost: cheap
        priority: {worker: 1}
        hw_run:
          cli: pi
          provider: zai
          default_model: glm-5.3-flash
          models:
            glm-5.3-flash:
              efforts: {low: low, high: high}
              default_effort: high
      - id: glm-alt
        can: [worker]
        cost: cheap
        priority: {worker: 3}
        hw_run:
          cli: pi
          provider: zai
          default_model: glm-5.3-flash
          models:
            glm-5.3-flash:
              efforts: {low: low, high: high}
              default_effort: high
      - id: deepseek-worker
        can: [worker]
        cost: cheap
        hw_run:
          cli: pi
          provider: deepseek
          default_model: deepseek-flash
          models:
            deepseek-flash:
              efforts: {low: low, high: high}
              default_effort: low
      - id: terra-worker
        can: [worker, reviewer]
        cost: mid
        priority: {worker: 9}
        hw_run:
          cli: pi
          provider: openai-codex
          default_model: gpt-6.1-terra
          models:
            gpt-6.1-terra:
              efforts: {low: low, high: high, max: max}
              default_effort: low
    scoring:
      min_samples: 5
      threshold: 0.7
      half_life_days: 14
      target_shares: {glm-5.3-flash: 0.5, deepseek-flash: 0.25, gpt-6.1-terra: 0.25}
      ladder:
        code: [ghost-model, glm-5.3-flash, deepseek-flash, gpt-6.1-terra]
        check: [glm-5.3-flash, gpt-6.1-terra]
    """
)

FAKE_PI = """
    echo '{"type":"session","id":"s1"}'
    echo '{"type":"message_end","message":{"role":"assistant","model":"%s","thinkingLevel":"%s","content":[{"type":"text","text":"%s"}]}}'
    echo '{"type":"agent_end"}'
"""


def synthetic_registry(path: Path) -> Path:
    """Канонический реестр (models.yaml) ровно из моделей вымышленного roster."""
    import yaml

    seen: dict[str, set] = {}
    for entry in yaml.safe_load(ROSTER)["models"]:
        block = entry.get("hw_run") or {}
        for key, spec in (block.get("models") or {}).items():
            seen.setdefault(key, set()).add(block["cli"])
            for token in ((spec or {}).get("efforts") or {}).values():
                seen.setdefault(token, set()).add(block["cli"])
    lines = ["models:"]
    for key, clis in seen.items():
        lines += [f"  {key}:", f"    runtimes: [{', '.join(sorted(clis))}]"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Временный HOME/XDG_STATE_HOME, вымышленный roster, фейковый pi без песочницы."""
    roster = tmp_path / "roster.yaml"
    roster.write_text(ROSTER, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(synthetic_registry(tmp_path / "models.yaml")))
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path / "jobs"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ())
    return bin_dir


def fake_pi(bin_dir: Path, answer: str = "fictional-secret-DEMO", model: str = "glm-5.3-flash",
            thinking: str = "high") -> None:
    body = FAKE_PI % (model, thinking, answer)
    path = bin_dir / "pi"
    path.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(body), encoding="utf-8")
    path.chmod(0o755)


def scores_file() -> Path:
    return Path(os.environ["XDG_STATE_HOME"]) / "hw-run" / "scores.jsonl"


def read_records() -> list[dict]:
    return [json.loads(line) for line in scores_file().read_text(encoding="utf-8").splitlines()]


def seed(env, records: list[dict]) -> None:
    """Записи с явным ts — для тестов свежести, долей и подсказок."""
    for record in records:
        hw_scores.append_record({"ts": time.time(), **record})


def run_ok(env, **kwargs) -> dict:
    """Задание в режиме review (умолчание) от агента с ролью reviewer — terra-worker: с решением
    владельца 30.11 воркер-only модель (glm-worker, glm-5.3-flash) режим review не запускает
    (hw_run._check_route), а фейковый pi называет модель и уровень запуска."""
    fake_pi(env, model="gpt-6.1-terra", thinking="high")
    return hw_run.run_task("terra-worker", "hi", timeout_s=10, start_timeout_s=5, **kwargs)


@pytest.mark.parametrize("kind", ["fifo", "deep"])
def test_completion_handles_unreadable_or_deep_stdout(env, monkeypatch, kind):
    fake_pi(env, model="gpt-6.1-terra", thinking="high")  # review — агент с ролью reviewer (30.11)
    original = hw_run._supervise

    def replace_output(proc, job, *args, **kwargs):
        result = original(proc, job, *args, **kwargs)
        path = job / "stdout.txt"
        path.unlink()
        if kind == "fifo":
            os.mkfifo(path)
        else:
            path.write_text("[" * 1500 + "0" + "]" * 1500 + "\n" + '{"x":' + "[" * 1500 + "0" + "]" * 1500 + '}\n')
        return result

    monkeypatch.setattr(hw_run, "_supervise", replace_output)
    previous = signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TimeoutError("completion hung")))
    signal.alarm(5)
    try:
        result = hw_run.run_task("terra-worker", "hi", timeout_s=10, start_timeout_s=5)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert result["status"] != "ok"
    assert (Path(result["job_dir"]) / "result.json").is_file()


def test_excessive_token_count_keeps_run(env, tmp_path):
    job = tmp_path / "large-token-job"
    job.mkdir()
    (job / "stdout.txt").write_text('{"tokens":{"output":1000000000000}}\n')
    hw_scores.record_run({"job_dir": str(job), "answer": "abcd"}, tmp_path)
    records = hw_scores.read_records()
    assert len(records) == 1 and records[0]["tokens"] is None


def test_oversized_stdout_line_marks_incomplete(env, tmp_path):
    job = tmp_path / "oversized-job"
    job.mkdir()
    (job / "stdout.txt").write_text('{"tokens":{"output":100},"padding":"' + 'x' * (1024 * 1024) + '"}\n' + '{"tokens":{"output":10}}\n')
    assert hw_scores.stdout_output_tokens(job) == (10, False)
    hw_scores.record_run({"job_dir": str(job), "answer": "abcd"}, tmp_path)
    assert read_records()[0]["tokens_source"] is None


def test_excess_speed_preserves_run_and_verdict(env, tmp_path):
    job = tmp_path / "fast-job"
    job.mkdir()
    (job / "stdout.txt").write_text(json.dumps({"tokens": {"output": 10**9}}) + "\n")
    key = {"job_id": "fast", "agent": "glm-worker", "model_key": "demo-model", "effort": "high"}
    hw_scores.record_run({**key, "job_dir": str(job), "elapsed_s": 1, "status": "ok"}, tmp_path)
    hw_scores.append_record({"ts": time.time(), "kind": "verdict", "job_id": "fast", "agent": "glm-worker", "model": "demo-model", "effort": "high", "task_type": "code", "verdict": "accept"})
    records = hw_scores.read_records()
    assert len(records) == 2
    assert records[0]["status"] == "ok" and records[0]["tokens_per_s"] is None
    assert records[1]["verdict"] == "accept"
    hw_scores.append_record({"ts": time.time(), "kind": "run", "status": "ok", "tokens_per_s": 10**9})
    assert hw_scores.read_records()[-1]["tokens_per_s"] is None


def test_huge_integer_tokens_preserves_run(env, tmp_path):
    job = tmp_path / "huge-job"
    job.mkdir()
    (job / "stdout.txt").write_text(json.dumps({"tokens": {"output": 10**400}}) + "\n")
    hw_scores.record_run({"job_dir": str(job), "status": "ok"}, tmp_path)
    records = hw_scores.read_records()
    assert len(records) == 1
    assert records[0]["status"] == "ok"
    assert records[0]["tokens"] is None


def test_record_run_stores_effort_source_and_preamble_bytes(env, tmp_path):
    """#664: хранилище оценок хранит источник уровня (default/explicit) и размер преамбулы
    запуска; без этих полей в итоге запись не меняется (None не пишется)."""
    job = tmp_path / "job-with-preamble"
    job.mkdir()
    (job / "stdout.txt").write_text(json.dumps({"tokens": {"output": 7}}) + "\n")
    hw_scores.record_run({"agent": "glm-worker", "model": "demo-model", "effort": "high",
                          "effort_source": "default", "preamble_bytes": 4321,
                          "job_dir": str(job), "elapsed_s": 1, "status": "ok"}, tmp_path)
    record = hw_scores.read_records()[0]
    assert record["effort_source"] == "default" and record["preamble_bytes"] == 4321
    hw_scores.record_run({"agent": "glm-worker", "model": "demo-model",
                          "job_dir": str(job), "status": "ok"}, tmp_path)
    bare = hw_scores.read_records()[1]
    assert "effort_source" not in bare and "preamble_bytes" not in bare
    # чужое значение источника не валит запись: поле просто не пишется (белый список)
    hw_scores.record_run({"agent": "glm-worker", "model": "demo-model",
                          "effort_source": " guess", "job_dir": str(job), "status": "ok"}, tmp_path)
    bad = hw_scores.read_records()[2]
    assert "effort_source" not in bad


def test_request_model_key_cannot_override_actual_result(env, tmp_path):
    import yaml
    roster = yaml.safe_load(ROSTER)
    roster["models"][0]["hw_run"]["models"]["demo-other"] = {"efforts": {"high": "high"}}
    Path(os.environ["HW_RUN_ROSTER"]).write_text(yaml.safe_dump(roster))
    job = Path(os.environ["HW_RUN_JOBS"]) / "substituted-job"
    job.mkdir(parents=True)
    (job / "result.json").write_text(json.dumps({"agent": "glm-worker", "resolved_model_id": "glm-5.3-flash", "effort": "high"}))
    (job / "request.json").write_text(json.dumps({"agent": "glm-worker", "model_key": "demo-other", "effort": "high"}))
    assert hw_run.main(["score", "substituted-job", "--verdict", "accept"]) == 2
    assert not scores_file().exists()


def test_receipt_missing_effort_uses_model_plan(env, tmp_path):
    job = Path(os.environ["HW_RUN_JOBS"]) / "effort-job"
    job.mkdir(parents=True)
    (job / "result.json").write_text(json.dumps({"agent": "glm-worker", "model_key": "glm-5.3-flash", "effort": None, "task_type": "code"}))
    assert hw_scores.cmd_score("effort-job", "accept")["effort"] == "high"


@pytest.mark.parametrize("field,wrong", [("agent", "glm-alt"), ("model_key", "deepseek-flash"), ("effort", "low")])
def test_conflicting_receipt_refused(env, tmp_path, field, wrong):
    job = Path(os.environ["HW_RUN_JOBS"]) / "conflict-job"
    job.mkdir(parents=True)
    result = {"agent": "glm-worker", "model_key": "glm-5.3-flash", "effort": "high"}
    (job / "result.json").write_text(json.dumps(result))
    (job / "request.json").write_text(json.dumps({**result, field: wrong}))
    assert hw_run.main(["score", "conflict-job", "--verdict", "accept"]) == 2
    assert not scores_file().exists()


@pytest.mark.parametrize("ambiguous", [False, True])
def test_old_receipt_uses_actual_model_not_new_default(env, tmp_path, ambiguous):
    import yaml
    roster = yaml.safe_load(ROSTER)
    block = roster["models"][0]["hw_run"]
    block.update(default_model="demo-new", models={
        "demo-old": {"id": "demo-actual", "efforts": {"high": "high"}},
        "demo-new": {"id": "demo-actual" if ambiguous else "demo-new", "efforts": {"high": "high"}},
    })
    Path(os.environ["HW_RUN_ROSTER"]).write_text(yaml.safe_dump(roster))
    job = Path(os.environ["HW_RUN_JOBS"]) / "old-job"
    job.mkdir(parents=True)
    (job / "result.json").write_text(json.dumps({"agent": "glm-worker", "requested_model": "demo-new", "resolved_model_id": "demo-actual", "effort": "high", "task_type": "code"}))
    if ambiguous:
        assert hw_run.main(["score", "old-job", "--verdict", "accept"]) == 2
        assert not scores_file().exists()
    else:
        assert hw_scores.cmd_score("old-job", "accept")["model"] == "demo-old"


def test_default_model_key_matches_explicit_score(env, tmp_path, monkeypatch):
    import yaml

    roster = yaml.safe_load(ROSTER)
    block = roster["models"][0]["hw_run"]
    block.update(cli="agy", default_model="demo-model", models={"demo-model": {"efforts": {"high": "demo-model-high"}, "default_effort": "high"}})
    Path(os.environ["HW_RUN_ROSTER"]).write_text(yaml.safe_dump(roster))
    monkeypatch.setattr(hw_run, "_registry_check", lambda *args: None)
    implicit = hw_run.resolve_plan("glm-worker")
    explicit = hw_run.resolve_plan("glm-worker", "demo-model")
    job = Path(os.environ["HW_RUN_JOBS"]) / "demo-job"
    job.mkdir(parents=True)
    receipt = {"agent": "glm-worker", "requested_model": None, "resolved_model_id": "demo-model-high", "effort": "high", "task_type": "code"}
    (job / "result.json").write_text(json.dumps(receipt))
    hw_scores.record_run({**receipt, "model_key": implicit["model_key"]}, tmp_path)
    verdict = hw_scores.cmd_score("demo-job", "accept")
    assert read_records()[0]["model"] == verdict["model"] == explicit["model_key"] == "demo-model"


# --- запись при завершении задания -------------------------------------------------------------


@pytest.mark.parametrize("event", [
    '{"type":"turn_end","message":{"usage":{"output":NaN}}}',
    '{"type":"turn_end","message":{"usage":{"output":Infinity}}}',
    '{"type":"turn_end","message":{"usage":[]}}',
    '{"tokens":{"output":"invalid"}}',
])
def test_invalid_usage_does_not_break_recording(env, tmp_path, event):
    job = tmp_path / "job"
    job.mkdir()
    (job / "stdout.txt").write_text(event + "\n", encoding="utf-8")
    hw_scores.record_run({"job_dir": str(job), "status": "ok", "answer": "test"}, tmp_path)
    record = read_records()[0]
    assert record["status"] == "ok"
    assert record["tokens_source"] is None
    assert record["tokens"] is None


def test_malformed_message_without_token_event_is_estimated(env, tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / "stdout.txt").write_text('{"type":"turn_end","message":[1]}\n')
    hw_scores.record_run({"job_dir": str(job), "status": "ok", "answer": "test"}, tmp_path)
    record = read_records()[0]
    assert record["status"] == "ok"
    assert record["tokens_source"] == "estimated"
    assert record["tokens"] == 1


def test_record_run_swallows_unexpected_exception(env, monkeypatch, capsys, tmp_path):
    def fail(_record):
        raise RuntimeError("sensitive detail")
    monkeypatch.setattr(hw_scores, "append_record", fail)
    hw_scores.record_run({"status": "ok"}, tmp_path)
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_run_record_whitelist_fields_only(env):
    fake_pi(env, model="gpt-6.1-terra", thinking="high")
    prompt = "synthetic private prompt"
    result = hw_run.run_task("terra-worker", prompt, timeout_s=10, start_timeout_s=5)
    assert result["status"] == "ok"
    lines = scores_file().read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert set(record) == set(RUN_FIELDS)
    assert type(record["started_at"]) is float
    assert 0 < record["started_at"] == result["started_at"] <= record["ts"]
    assert record["kind"] == "run"
    assert record["school"] == "ecc"  # школа по умолчанию (#665)
    assert record["agent"] == "terra-worker"
    assert record["model"] == "gpt-6.1-terra"  # requested_model пуст — берётся resolved
    assert record["effort"] == "high"  # high есть в efforts — он и уровень по умолчанию (#664)
    assert record["status"] == "ok"
    assert record["effort_match"] is True
    # скорость: длина ответа, оценка токенов (счётчика у фейкового pi нет), токены/с
    assert record["answer_chars"] == len("fictional-secret-DEMO")
    assert record["tokens_source"] == "estimated"
    assert record["tokens"] == -(-record["answer_chars"] // 4)  # ceil(answer_chars / 4)
    assert record["tokens_per_s"] == (
        round(record["tokens"] / result["elapsed_s"], 2) if result["elapsed_s"] > 0 else None
    )
    # Scores keep counts, not prompt or answer text, paths, or environment.
    raw = lines[0]
    for private in ("fictional-secret-DEMO", prompt, result["job_dir"], result["workdir"]):
        assert private not in raw
    for banned in ("answer", "prompt", "stderr_tail", "workdir", "session_id", "env"):
        assert banned not in record


def test_task_type_defaults_by_mode(env, tmp_path):
    run_ok(env)  # review по умолчанию
    workdir = tmp_path / "impl"
    workdir.mkdir()
    fake_pi(env)  # правка — от воркера glm-worker: фейк называет его модель
    result = hw_run.run_task(
        "glm-worker", "hi", timeout_s=10, start_timeout_s=5, write=True, workdir=workdir
    )
    assert result["status"] == "ok"
    records = read_records()
    assert [r["task_type"] for r in records] == ["review", "code"]
    request = json.loads((Path(result["job_dir"]) / "request.json").read_text(encoding="utf-8"))
    assert request["task_type"] == "code"
    assert json.loads((Path(result["job_dir"]) / "result.json").read_text())["task_type"] == "code"


def test_explicit_task_type_lands_in_request_and_record(env):
    fake_pi(env, model="gpt-6.1-terra", thinking="high")  # review — агент с ролью reviewer (30.11)
    result = hw_run.run_task("terra-worker", "hi", timeout_s=10, start_timeout_s=5, task_type="large")
    assert result["status"] == "ok"
    request = json.loads((Path(result["job_dir"]) / "request.json").read_text(encoding="utf-8"))
    assert request["task_type"] == "large"
    assert read_records()[0]["task_type"] == "large"


# --- школа запуска в хранилище (#665): схема только дополняется, старые записи — «неизвестно» ------


def test_explicit_school_lands_in_request_and_record(env):
    fake_pi(env, model="gpt-6.1-terra", thinking="high")  # review — агент с ролью reviewer (30.11)
    result = hw_run.run_task("terra-worker", "hi", timeout_s=10, start_timeout_s=5, school="matt")
    assert result["status"] == "ok"
    request = json.loads((Path(result["job_dir"]) / "request.json").read_text(encoding="utf-8"))
    assert request["school"] == request["preset"] == "matt"  # preset — прежнее имя до перехода
    assert read_records()[0]["school"] == "matt"


def test_old_records_without_the_school_read_as_unknown(env, capsys):
    """Записи до школ поля не имеют: читаются, остаются отдельной группой «неизвестно» и не
    ломают stats."""
    old = {"kind": "run", "job_id": "job-old", "repo": "proj", "agent": "terra-worker",
           "model": "gpt-6.1-terra", "effort": "high", "task_type": "review", "status": "ok", "rc": 0}
    seed(env, [old, {**old, "job_id": "job-older"}])
    run_ok(env)  # новая запись той же связки — со школой ecc
    assert hw_run.main(["stats", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schools"] == [{"school": "неизвестно", "runs": 2}, {"school": "ecc", "runs": 1}]
    assert payload["keys"][0]["n"] == 3  # старые записи по-прежнему считаются в оценке
    assert hw_run.main(["stats"]) == 0
    assert "запусков по школам: неизвестно 2, ecc 1" in capsys.readouterr().out


def test_refusal_counts_in_schools_like_in_kinds(env, capsys):
    """Отказ маршрута до старта исполнителя (status refused) — запись kind: run: разрез по
    школам считает её так же, как разрез по видам (ревью #665: одна запись — одна школа и
    один вид, итоги запусков в обоих разрезах совпадают)."""
    seed(env, [{"kind": "run", "agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
                "task_type": "review", "work_kind": "bugfix", "school": "matt",
                "status": "refused", "reason": "отказ confinement"}])
    run_ok(env)
    assert hw_run.main(["stats", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schools"] == [{"school": "ecc", "runs": 1}, {"school": "matt", "runs": 1}]
    assert payload["kinds"] == [{"kind": "bugfix", "runs": 1, "low_data": True},
                                {"kind": "review", "runs": 1, "low_data": True}]
    assert hw_run.main(["stats"]) == 0
    assert "запусков по школам: ecc 1, matt 1" in capsys.readouterr().out


def test_school_of_a_verdict_is_the_school_of_its_job(env):
    make_job_request(env, school="poteto")
    (Path(os.environ["HW_RUN_JOBS"]) / "job-x9" / "result.json").write_text(
        json.dumps({"task_type": "review", "school": "poteto"}), encoding="utf-8")
    assert hw_scores.cmd_score("job-x9", "accept")["school"] == "poteto"
    make_job_request(env, "job-x8")  # квитанция, записанная до школ
    (Path(os.environ["HW_RUN_JOBS"]) / "job-x8" / "result.json").write_text(
        json.dumps({"task_type": "review"}), encoding="utf-8")
    verdict = hw_scores.cmd_score("job-x8", "accept")
    assert "school" not in verdict and hw_scores.record_school(verdict) == "неизвестно"


def test_record_with_a_malformed_school_is_skipped_by_the_reader(env):
    """Школа в записи — строка-идентификатор; чужая форма пропускается читателем, как у ключей."""
    assert hw_scores._well_formed({"ts": 1, "kind": "run", "school": "matt"})
    assert not hw_scores._well_formed({"ts": 1, "kind": "run", "school": "matt\n"})
    assert not hw_scores._well_formed({"ts": 1, "kind": "run", "school": 7})
    scores_file().parent.mkdir(parents=True, mode=0o700)
    scores_file().write_text(
        '{"ts": 1, "kind": "run", "school": "bad school"}\n'
        '{"ts": 2, "kind": "run", "agent": "glm-worker"}\n', encoding="utf-8")
    assert [r.get("agent") for r in hw_scores.read_records()] == ["glm-worker"]


# --- имя репозитория из .git/config без запуска git (S7) ---------------------------------------


def write_git_config(path: Path, url: str) -> None:
    path.parent.mkdir(parents=True)
    path.write_text(
        "[core]\n\tbare = false\n[remote \"origin\"]\n\turl = " + url + "\n", encoding="utf-8"
    )


def test_repo_name_reads_git_config_without_running_git(monkeypatch, tmp_path):
    """S7: имя берётся из текста .git/config, git не запускается вовсе."""
    repo = tmp_path / "projrepo"
    write_git_config(repo / ".git" / "config", "https://alice:demo@example.invalid/org/proj.git")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("git запускать нельзя")

    monkeypatch.setattr(subprocess, "run", forbidden)  # любой запуск git сломает тест
    assert hw_scores.repo_name(repo) == "proj"


def test_repo_name_without_origin_falls_back_to_root_name(tmp_path):
    repo = tmp_path / "plainrepo"
    write_git_config(repo / ".git" / "config", "")
    assert hw_scores.repo_name(repo) == "plainrepo"  # нет remote — basename папки с .git
    assert hw_scores.repo_name(tmp_path / "not-a-repo") == "unknown"


def test_repo_name_through_worktree_commondir(tmp_path):
    """S7: у worktree .git — файл с gitdir:, общий каталог находится через commondir."""
    main = tmp_path / "mainrepo"
    write_git_config(main / ".git" / "config", "https://example.invalid/org/wtrepo.git")
    wt_git = main / ".git" / "worktrees" / "wt"
    wt_git.mkdir(parents=True)
    (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
    assert hw_scores.repo_name(wt) == "wtrepo"
    # относительный gitdir в .git-файле — тоже читается
    wt2 = tmp_path / "wt2"
    wt2.mkdir()
    (wt2 / ".git").write_text("gitdir: ../mainrepo/.git/worktrees/wt\n", encoding="utf-8")
    assert hw_scores.repo_name(wt2) == "wtrepo"


def test_git_metadata_reads_capped_and_nofollow(tmp_path):
    """S7: каждый файл git-метаданных — O_NOFOLLOW и не больше 64 КБ."""
    repo = tmp_path / "bigrepo"
    config = repo / ".git" / "config"
    config.parent.mkdir(parents=True)
    config.write_text("#" + "x" * 70_000 + '\n[remote "origin"]\nurl = https://example.invalid/org/bigrepo.git\n',
                      encoding="utf-8")
    assert hw_scores.repo_name(repo) == "bigrepo"  # url за лимитом не прочитан — запасное имя
    link = tmp_path / "linkedrepo"
    (link / ".git").parent.mkdir(parents=True)
    (link / ".git").symlink_to(repo / ".git")  # симлинк на .git — config сквозь него не читается
    assert hw_scores.repo_name(link) == "linkedrepo"


# --- имя репозитория ---------------------------------------------------------------------------


def test_repo_name_from_remote_url():
    assert hw_scores.repo_name_from_url("https://alice:demo@example.invalid/org/proj.git") == "proj"
    assert hw_scores.repo_name_from_url("git@example.invalid:org/proj.git") == "proj"
    assert hw_scores.repo_name_from_url("/srv/plain/repo.git") == "repo"


def test_repo_name_invalid_becomes_unknown():
    assert hw_scores.safe_repo_name("pro j") == "unknown"
    assert hw_scores.safe_repo_name("") == "unknown"
    assert hw_scores.safe_repo_name("x" * 65) == "unknown"
    assert hw_scores.safe_repo_name("ok.name-1") == "ok.name-1"


def test_repo_record_from_job_workdir(env, tmp_path):
    repo = tmp_path / "projrepo"
    repo.mkdir()
    for args in (["init", "-q"], ["remote", "add", "origin", "https://alice:demo@example.invalid/org/proj.git"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    fake_pi(env, model="gpt-6.1-terra", thinking="high")  # review — агент с ролью reviewer (30.11)
    result = hw_run.run_task("terra-worker", "hi", timeout_s=10, start_timeout_s=5, workdir=repo)
    assert result["status"] == "ok"
    assert read_records()[0]["repo"] == "proj"


def test_repo_without_remote_falls_back_to_git_top(env, tmp_path):
    repo = tmp_path / "plainrepo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    assert hw_scores.repo_name(repo) == "plainrepo"
    assert hw_scores.repo_name(tmp_path / "not-a-repo") == "unknown"


# --- хранилище ---------------------------------------------------------------------------------


def test_parallel_appends_keep_lines_whole(env):
    module_dir = str(Path(hw_scores.__file__).parent)
    worker = textwrap.dedent(
        """
        import sys
        sys.path.insert(0, %r)
        import hw_scores
        for i in range(50):
            hw_scores.append_record({
                "kind": "run", "worker": %%d, "i": i,
                "answer_chars": i, "tokens": i * 2,
                "tokens_source": "reported", "tokens_per_s": 1.5,
            })
        """ % module_dir
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", worker % w], env=dict(os.environ))
        for w in range(8)
    ]
    for proc in procs:
        assert proc.wait(timeout=60) == 0
    lines = scores_file().read_text(encoding="utf-8").splitlines()
    assert len(lines) == 400
    seen = set()
    for line in lines:  # ни одной битой строки
        record = json.loads(line)
        seen.add((record["worker"], record["i"]))
    assert len(seen) == 400


@pytest.mark.parametrize("test_umask", [None, 0o002], ids=["default", "umask0002"])
def test_symlinked_store_refuses_write_but_job_stays_ok(env, test_umask):
    """Запись сквозь симлинк отказывается, задание остаётся ok. Параметр umask0002
    повторяет юнит hw-run-night.service (UMask=0002): без явного chmod каталог
    состояния выходит 0775, и общий замок задач отказывает — иначе днём тест
    зелёный, а ночью падает."""
    previous = os.umask(test_umask) if test_umask is not None else None
    try:
        path = scores_file()
        path.parent.mkdir(parents=True)
        path.parent.chmod(0o700)  # как в test_existing_store_with_loose_mode_refuses_write
        target = path.parent / "elsewhere.jsonl"
        target.write_text("keeper\n", encoding="utf-8")
        path.symlink_to(target)
        result = run_ok(env)
        assert result["status"] == "ok"  # отказ записи оценки не меняет результат задания
        assert path.is_symlink() and target.read_text() == "keeper\n"
        with pytest.raises(hw_scores.ScoresError):  # сквозь симлинк хранилище не читается
            hw_scores.read_records()
    finally:
        if previous is not None:
            os.umask(previous)


def test_record_failure_prints_one_bare_warning_line(env, tmp_path, monkeypatch):
    import contextlib
    import io

    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(blocker))  # каталог хранилища не создать
    buffer = io.StringIO()
    with contextlib.redirect_stderr(buffer):
        hw_scores.record_run({"job_id": "j1", "status": "ok"}, tmp_path, "code")
    message = buffer.getvalue().strip()
    assert message.startswith("hw-run warning:")
    assert len(message.splitlines()) == 1
    assert str(blocker) not in message  # одна строка без деталей


# --- хранилище: чужой файл, короткая запись, блокировка, лимиты чтения, подмена каталога -------


def test_existing_store_with_loose_mode_refuses_write(env):
    """C1/S3: существующий файл не 0600 не дописывается и не переписывается молча."""
    target = scores_file()
    target.parent.mkdir(parents=True)
    target.parent.chmod(0o700)
    target.write_text(json.dumps({"kind": "run", "ts": 1}) + "\n", encoding="utf-8")
    os.chmod(target, 0o644)
    import contextlib
    import io

    buffer = io.StringIO()
    with contextlib.redirect_stderr(buffer):
        hw_scores.record_run({"job_id": "j1", "status": "ok"}, Path("."), "code")
    assert "hw-run warning:" in buffer.getvalue()  # отказ записи — одной строкой в stderr
    assert os.stat(target).st_mode & 0o777 == 0o644  # права не молча исправлены
    assert target.read_text(encoding="utf-8").count("\n") == 1  # ничего не дописано


def test_store_owned_by_other_user_refuses_write(env):
    """C1/S3: чужой владелец хранилища — запись отказывается (проверка uid после открытия)."""
    target = scores_file()
    target.parent.mkdir(parents=True)
    target.write_text("x\n", encoding="utf-8")
    os.chmod(target, 0o600)
    target.parent.chmod(0o700)
    real_stat = os.fstat

    def foreign_stat(fd):
        result = real_stat(fd)
        if result.st_ino != target.stat().st_ino:
            return result
        return os.stat_result(
            (result.st_mode, result.st_ino, result.st_dev, result.st_nlink,
             result.st_uid + 1, result.st_gid, result.st_size, result.st_atime,
             result.st_mtime, result.st_ctime)
        )

    import unittest.mock
    with unittest.mock.patch.object(hw_scores.os, "fstat", foreign_stat):
        with pytest.raises(OSError):
            hw_scores.append_record({"kind": "run", "ts": 2})
    assert target.read_text(encoding="utf-8") == "x\n"


def test_store_hardlink_refuses_write(env):
    """S3: хранилище с вторым жёстким линком — отказ записи."""
    target = scores_file()
    target.parent.parent.mkdir(parents=True)
    os.mkdir(target.parent, 0o700)
    os.chmod(target.parent, 0o700)
    target.write_text("x\n", encoding="utf-8")
    os.chmod(target, 0o600)
    os.link(target, target.parent / "second-name")
    with pytest.raises(OSError):
        hw_scores.append_record({"kind": "run", "ts": 2})
    assert target.read_text(encoding="utf-8") == "x\n"


def test_store_locked_too_long_refuses_without_hanging(env, monkeypatch):
    """S3: flock неблокирующий с повтором до LOCK_WAIT_S; дольше — отказ, задание не страдает."""
    target = scores_file()
    target.parent.mkdir(parents=True)
    target.parent.chmod(0o700)
    target.touch(mode=0o600)
    target.chmod(0o600)
    holder = textwrap.dedent(
        """
        import fcntl, sys, time
        handle = open(sys.argv[1], "r")
        fcntl.flock(handle, fcntl.LOCK_EX)
        print("locked", flush=True)
        time.sleep(5)
        """
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder, str(target)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert proc.stdout.readline().strip() == "locked"
        monkeypatch.setattr(hw_scores, "LOCK_WAIT_S", 0.3)
        started = time.monotonic()
        with pytest.raises(OSError):
            hw_scores.append_record({"kind": "run", "ts": 2})
        assert time.monotonic() - started < 3  # не ждёт чужой sleep до конца
    finally:
        proc.kill()
        proc.wait()


def test_short_write_is_completed_to_full_line(env, monkeypatch):
    """C2: короткая запись не портит строку — пишем до полной записи."""
    target = scores_file()
    target.parent.parent.mkdir(parents=True)
    os.mkdir(target.parent, 0o700)
    os.chmod(target.parent, 0o700)
    real_write = os.write
    calls = {"n": 0}

    def flaky_write(fd, data):
        calls["n"] += 1
        if calls["n"] == 1:
            return real_write(fd, data[: len(data) // 2])  # короткая запись
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", flaky_write)
    hw_scores.append_record({"kind": "run", "ts": 1, "status": "ok"})
    monkeypatch.undo()
    assert calls["n"] >= 2  # дописано следующим вызовом
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["kind"] == "run"  # строка цела


def test_failed_write_rolls_back_to_previous_bytes(env, monkeypatch):
    """C2: при ошибке записи хранилище откатывается к прежнему размеру под flock —
    битая полустрока не остаётся."""
    target = scores_file()
    target.parent.parent.mkdir(parents=True)
    os.mkdir(target.parent, 0o700)
    os.chmod(target.parent, 0o700)
    hw_scores.append_record({"kind": "run", "ts": 1, "status": "ok"})
    before = target.read_bytes()
    real_write = os.write

    def broken_write(fd, data):
        real_write(fd, data[:2])
        raise OSError(errno.ENOSPC, "имитация переполнения")

    monkeypatch.setattr(os, "write", broken_write)
    with pytest.raises(OSError):
        hw_scores.append_record({"kind": "run", "ts": 2, "status": "ok"})
    monkeypatch.undo()
    assert target.read_bytes() == before  # ни битой строки, ни лишних байтов


def test_fifo_store_refuses_without_hanging(env):
    """S4: FIFO на месте хранилища — отказ, а не зависание на открытии."""
    path = scores_file()
    path.parent.mkdir(parents=True)
    os.mkfifo(path)

    def timeout(_signum, _frame):
        raise TimeoutError("read_records завис на FIFO")

    previous = signal.signal(signal.SIGALRM, timeout)
    signal.alarm(5)
    try:
        started = time.monotonic()
        with pytest.raises(hw_scores.ScoresError):
            hw_scores.read_records()
        assert time.monotonic() - started < 2  # отказ сразу, а не по таймауту сигнала
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def test_reader_caps_tail_lines_and_record_count(env, monkeypatch):
    """S5: лимиты чтения — хвост файла, короткие строки, последние записи."""
    monkeypatch.setattr(hw_scores, "STORE_LIMIT_BYTES", 300)
    monkeypatch.setattr(hw_scores, "LINE_LIMIT_BYTES", 200)
    monkeypatch.setattr(hw_scores, "RECORD_LIMIT", 5)
    target = scores_file()
    target.parent.parent.mkdir(parents=True)
    os.mkdir(target.parent, 0o700)
    os.chmod(target.parent, 0o700)
    lines = [json.dumps({"kind": "run", "ts": i, "status": "ok"}) for i in range(10)]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(target, 0o600)
    records = hw_scores.read_records()
    assert [r["ts"] for r in records] == [5, 6, 7, 8, 9]  # последние RECORD_LIMIT записей
    with open(target, "a", encoding="utf-8") as handle:  # строка длиннее LINE_LIMIT — пропуск
        handle.write(json.dumps({"kind": "run", "ts": 100, "reason": "x" * 500}) + "\n")
    assert all(r["ts"] != 100 for r in hw_scores.read_records())


def test_reader_skips_deep_json_and_keeps_only_last_records(env, monkeypatch):
    target = scores_file()
    target.parent.mkdir(parents=True, mode=0o700)
    target.parent.chmod(0o700)
    with target.open("w") as out:
        out.write("[" * 1500 + "0" + "]" * 1500 + "\n")
        out.write('{"ts":1}\n' * 1_000_000)
    assert len(hw_scores.read_records()) == 100_000


def test_reader_ignores_append_after_snapshot(env, monkeypatch):
    target = scores_file()
    target.parent.mkdir(parents=True, mode=0o700)
    target.parent.chmod(0o700)
    target.write_text('{"ts":1}\n')
    original = os.fstat
    calls = 0

    def append_after_snapshot(fd):
        nonlocal calls
        st = original(fd)
        if st.st_ino == target.stat().st_ino:
            calls += 1
            if calls == 2:
                with target.open("a") as handle:
                    handle.write('{"ts":2}\n')
        return st

    monkeypatch.setattr(os, "fstat", append_after_snapshot)
    assert [r["ts"] for r in hw_scores.read_records()] == [1]


def test_directory_swap_after_check_refuses(env, monkeypatch, tmp_path):
    """S6: подмена каталога хранилища между проверкой и открытием не даёт записи в чужой
    каталог — файл открывается относительно проверенного dir_fd."""
    real = scores_file().parent
    real.mkdir(parents=True, mode=0o700)
    real.chmod(0o700)
    evil = tmp_path / "evil-place"
    evil.mkdir()
    original_open = os.open
    swapped = {"done": False}

    def swap_and_open(path, *args, **kwargs):
        if not swapped["done"] and kwargs.get("dir_fd") is not None:
            swapped["done"] = True
            shutil.move(str(real), str(tmp_path / "moved-away"))
            os.symlink(str(evil), str(real))  # на месте каталога — симлинк в чужой
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_and_open)
    hw_scores.append_record({"kind": "run", "ts": 1})
    monkeypatch.undo()
    assert swapped["done"]
    assert (tmp_path / "moved-away" / "scores.jsonl").exists()
    assert list(evil.iterdir()) == []  # в подменённый каталог ничего не легло


# --- статистика ---------------------------------------------------------------------------------


def run_records(agent, model, effort, task_type, status, n, ts=None, elapsed=10.0, speed=True):
    return [
        {
            "kind": "run",
            "job_id": f"job-{agent}-{i}",
            "repo": "proj",
            "agent": agent,
            "model": model,
            "effort": effort,
            "task_type": task_type,
            "status": status,
            "reason": None if status == "ok" else "limit",
            "rc": 0 if status == "ok" else 1,
            "effort_match": True,
            "elapsed_s": elapsed,
            **({
                "answer_chars": 400,
                "tokens": 100,
                "tokens_source": "reported",
                "tokens_per_s": 10.0,
            } if speed else {}),
            **({"ts": ts} if ts is not None else {}),
        }
        for i in range(n)
    ]


def verdict_records(agent, model, effort, task_type, accepts, returns_):
    return [
        {
            "kind": "verdict",
            "job_id": f"v-{agent}-{i}",
            "repo": "proj",
            "agent": agent,
            "model": model,
            "effort": effort,
            "task_type": task_type,
            "verdict": "accept" if i < accepts else "return",
            "owner": None,
            "chain": None,
        }
        for i in range(accepts + returns_)
    ]


def test_stats_low_data_then_scored(env):
    base = run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 3)
    seed(env, base)
    data = hw_scores.cmd_stats(as_json=True)
    assert data["keys"][0]["n"] == 3
    assert data["keys"][0]["score"] is None  # «мало данных»
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 7))
    data = hw_scores.cmd_stats(as_json=True)
    row = data["keys"][0]
    assert row["n"] == 10
    assert row["score"] == pytest.approx(1.0)


def test_stats_shares_and_signal(env):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 5))
    seed(env, run_records("terra-worker", "gpt-6.1-terra", "max", "review", "ok", 6))
    data = hw_scores.cmd_stats(as_json=True)
    shares = {s["model"]: s for s in data["shares"]}
    assert shares["glm-5.3-flash"]["actual"] == pytest.approx(5 / 11, rel=0.01)
    assert shares["glm-5.3-flash"]["target"] == pytest.approx(0.5)
    assert data["signal"] == "СИГНАЛ: доля glm-5.3-flash 45% < цели 50%"
    text = hw_scores.render_stats(data)
    assert "СИГНАЛ: доля glm-5.3-flash 45% < цели 50%" in text
    assert "мало данных" not in text  # обе модели набрали по 5+


def test_stats_repo_filter_and_median(env):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 6))
    other = run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 6, elapsed=2.0)
    for record in other:
        record["repo"] = "otherrepo"
    seed(env, other)
    data = hw_scores.cmd_stats(as_json=True)
    # репозиторий не входит в ключ: без фильтра одна строка из обеих реп
    assert len(data["keys"]) == 1 and data["keys"][0]["n"] == 12
    assert data["keys"][0]["median_elapsed_s"] == pytest.approx(6.0)
    only = hw_scores.cmd_stats(repo="otherrepo", as_json=True)
    assert len(only["keys"]) == 1 and only["keys"][0]["n"] == 6
    assert only["keys"][0]["median_elapsed_s"] == pytest.approx(2.0)


def test_fresh_successes_outweigh_old_failures(env):
    now = time.time()
    old = now - 4 * 14 * 86400  # четыре периода полураспада: вес 1/16
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "failed", 5, ts=old))
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 5, ts=now))
    data = hw_scores.cmd_stats(as_json=True)
    score = data["keys"][0]["score"]
    assert score is not None
    # 5 свежих успехов (вес 1) против 5 старых провалов (вес 1/16): доля ≈ 5/5.3125 ≈ 0.94
    assert score == pytest.approx(5 / (5 + 5 / 16), rel=0.01)
    assert score > 0.9


def test_effort_mismatch_and_owner_mark_change_score(env):
    now = time.time()
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 4, ts=now))
    mismatch = run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 1, ts=now)[0]
    mismatch["effort_match"] = False  # success требует effort_match не false
    seed(env, [mismatch])
    data = hw_scores.cmd_stats(as_json=True)
    assert data["keys"][0]["score"] == pytest.approx(4 / 5)
    # пометка владельца bad = 0 с двойным весом: (4*1) / (4*1 + 1*2) = 2/3
    seed(env, [{"kind": "verdict", "job_id": "j1", "repo": "proj", "agent": "glm-worker",
                "model": "glm-5.3-flash", "effort": "high", "task_type": "review",
                "verdict": "accept", "owner": "bad", "chain": None, "ts": now}])
    data = hw_scores.cmd_stats(as_json=True)
    # в знаменателе и провальный mismatch-прогон (вес 1), и пометка владельца (вес 2): 4/7
    assert data["keys"][0]["score"] == pytest.approx(4 / 7, rel=0.01)


# --- форма записей читателя (C3/S2) ---------------------------------------------------------------


def test_mistyped_records_are_skipped_not_crash(env):
    """C3/S2: записи с полем не того типа или вне границ читатель пропускает —
    stats и suggest не падают от содержимого хранилища."""
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 6))
    bad = [
        {"ts": time.time(), "kind": "run", "agent": ["glm-worker"], "model": "glm-5.3-flash",
         "effort": "high", "task_type": "check", "status": "ok", "elapsed_s": []},
        {"ts": time.time(), "kind": "run", "agent": "glm-worker", "model": {"name": 1},
         "effort": "high", "task_type": "check", "status": "ok"},
        {"ts": time.time(), "kind": "run", "agent": "glm-worker", "model": "glm-5.3-flash",
         "effort": "high", "task_type": "check", "status": "ok", "elapsed_s": "много"},
        {"ts": time.time(), "kind": "run", "agent": "glm-worker", "model": "glm-5.3-flash",
         "effort": "high", "task_type": "check", "status": "ok", "tokens": -5,
         "tokens_source": "reported"},
        {"ts": time.time(), "kind": "run", "agent": "glm-worker", "model": "glm-5.3-flash",
         "effort": "high", "task_type": "check", "status": "ok", "tokens_source": "guessed",
         "tokens": 5},
        {"ts": "вчера", "kind": "run", "agent": "glm-worker", "model": "glm-5.3-flash",
         "effort": "high", "task_type": "check", "status": "ok"},
    ]
    with open(scores_file(), "a", encoding="utf-8") as handle:
        for record in bad:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    data = hw_scores.cmd_stats(as_json=True)  # не падает (раньше — TypeError от float([]))
    assert data["keys"][0]["n"] == 6  # чужие записи в статистику не попали
    assert hw_run.main(["suggest", "--task-type", "check"]) == 0  # suggest тоже не падает


def test_speed_fields_validated_like_others(env):
    """C3/S1 для новых полей скорости: числа — только числа в разумных пределах,
    tokens_source — только reported или estimated; неверная скорость обнуляется."""
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 6))
    bad = [
        {"ts": time.time(), "kind": "run", "agent": "glm-worker", "model": "glm-5.3-flash",
         "effort": "high", "task_type": "review", "status": "ok", "answer_chars": -1,
         "tokens": 10, "tokens_source": "estimated"},
        {"ts": time.time(), "kind": "run", "agent": "glm-worker", "model": "glm-5.3-flash",
         "effort": "high", "task_type": "review", "status": "ok", "answer_chars": 10,
         "tokens": 10 ** 12, "tokens_source": "reported"},
        {"ts": time.time(), "kind": "run", "agent": "glm-worker", "model": "glm-5.3-flash",
         "effort": "high", "task_type": "review", "status": "ok", "answer_chars": 10,
         "tokens": 10, "tokens_source": "reported", "tokens_per_s": -3},
    ]
    with open(scores_file(), "a", encoding="utf-8") as handle:
        for record in bad:
            handle.write(json.dumps(record) + "\n")
    data = hw_scores.cmd_stats(as_json=True)
    assert data["keys"][0]["n"] == 7
    assert hw_scores.read_records()[-1]["tokens_per_s"] is None
    assert hw_scores.render_stats(data)  # текстовая таблица не падает


# --- вердикты -----------------------------------------------------------------------------------


def make_job(env, job_id="job-x1") -> Path:
    job = Path(os.environ["HW_RUN_JOBS"]) / job_id
    job.mkdir(parents=True)
    (job / "request.json").write_text(
        json.dumps({
            "agent": "glm-worker",
            "requested_model": None,
            "resolved_model_id": "glm-5.3-flash",
            "effort": "high",
            "task_mode": "review",
            "task_type": "review",
            "workdir": str(Path(os.environ["HW_RUN_JOBS"])),
            "prompt": "fictional-secret-DEMO",
        }),
        encoding="utf-8",
    )
    (job / "result.json").write_text(
        json.dumps({"job_id": job_id, "agent": "glm-worker", "model_key": "glm-5.3-flash",
                    "resolved_model_id": "glm-5.3-flash", "effort": "high", "status": "ok",
                    "answer": "fictional-secret-DEMO", "task_type": "review", "mode": "review"}),
        encoding="utf-8",
    )
    return job


def test_score_verdicts_iterations_and_return_share(env):
    """Итерации до ПРИНЯТО — по цепочке заданий: у одного задания бывает один вердикт (#663,
    круг 3), поэтому круги цепочки — три задания."""
    for round_no, verdict in enumerate(("return", "return", "accept"), 1):
        make_job(env, f"job-x{round_no}")
        record = hw_scores.cmd_score(f"job-x{round_no}", verdict, chain="rounds")
        assert record["kind"] == "verdict"
        assert set(record) <= set(VERDICT_FIELDS)  # только поля вердикта, не тексты
        assert record["model"] == "glm-5.3-flash"
        assert record["task_type"] == "review"
    raw = scores_file().read_text(encoding="utf-8")
    assert "fictional-secret-DEMO" not in raw  # в хранилище только ключ задания, не тексты
    data = hw_scores.cmd_stats(as_json=True)
    row = data["keys"][0]
    assert row["n"] == 3
    assert row["accept_share"] == pytest.approx(1 / 3, rel=0.01)  # доля ПРИНЯТО из verdict
    assert row["mean_iterations"] == pytest.approx(3.0)
    # score 3.0: 2 возврата + принятая попытка = 3 итерации


def test_score_with_chain_groups_across_jobs(env):
    make_job(env, "job-a")
    make_job(env, "job-b")
    make_job(env, "job-c")
    hw_scores.cmd_score("job-a", "return", chain="chain-1")
    hw_scores.cmd_score("job-b", "return", chain="chain-1")
    hw_scores.cmd_score("job-c", "accept", chain="chain-1")
    data = hw_scores.cmd_stats(as_json=True)
    row = data["keys"][0]
    assert row["mean_iterations"] == pytest.approx(3.0)  # одна цепочка из трёх заданий
    assert row["accept_share"] == pytest.approx(1 / 3, rel=0.01)


def test_score_refuses_a_second_verdict_for_the_same_job(env):
    """Один вердикт на задание (#663, находка 2 круга 3): ручной score не пишет второй вердикт
    молча — отказ с причиной и кодом 2 у CLI; запись остаётся одна."""
    make_job(env)
    hw_scores.cmd_score("job-x1", "return")
    with pytest.raises(hw_scores.ScoresError, match="уже записан вердикт"):
        hw_scores.cmd_score("job-x1", "accept")
    assert hw_run.main(["score", "job-x1", "--verdict", "accept", "--owner", "bad"]) == 2
    assert [r["verdict"] for r in read_records() if r["kind"] == "verdict"] == ["return"]


def test_score_existence_check_sees_the_decision_file_not_the_journal_tail(env, monkeypatch):
    """#663 v2: «вердикт уже есть» видно по файлу решения рядом с журналом — даже когда хвост
    чтения stats вердикта не показывает."""
    make_job(env)
    record = hw_scores.cmd_score("job-x1", "return")
    assert json.loads(hw_scores.decision_path("job-x1").read_text(encoding="utf-8")) == record
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 4))
    monkeypatch.setattr(hw_scores, "RECORD_LIMIT", 3)
    assert not any(r["kind"] == "verdict" for r in hw_scores.read_records())  # хвост вердикта не видит
    with pytest.raises(hw_scores.ScoresError, match="уже записан вердикт"):
        hw_scores.cmd_score("job-x1", "accept")
    assert len(read_records()) == 5  # второй записи нет
    monkeypatch.setattr(hw_scores, "RECORD_LIMIT", 100_000)


def test_decision_file_without_journal_still_closes_the_question(env, monkeypatch):
    """#663 v2: файл решения без строки журнала закрывает вопрос (effective_verdict)."""
    make_job(env)
    hw_scores.scores_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hw_scores.verdict_key(Path(os.environ["HW_RUN_JOBS"]) / "job-x1")
    record = hw_scores._verdict_record(key, "return")
    assert hw_scores._publish_decision_file(hw_scores.decision_path("job-x1"), record)
    assert hw_scores.effective_verdict("job-x1", [])["verdict"] == "return"
    with pytest.raises(hw_scores.ScoresError, match="уже записан вердикт"):
        hw_scores.cmd_score("job-x1", "accept")


def test_suggest_prefer_speed_counts_decision_file_without_journal(env, capsys):
    """#663 v2: suggest/--prefer-speed берут долю принятых из effective_verdict, не из хвоста журнала."""
    hw_scores.scores_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    seeded = []
    for idx in range(5):
        for verdict, elapsed, status in (("accept", 5.0, "ok"), ("return", 50.0, "failed")):
            jid = f"job-{verdict[0]}{idx}"
            make_job(env, jid)
            job = Path(os.environ["HW_RUN_JOBS"]) / jid
            for name, extra in (("request.json", {"task_type": "code", "task_mode": "implementation"}),
                                ("result.json", {"task_type": "code", "mode": "implementation"})):
                data = json.loads((job / name).read_text(encoding="utf-8"))
                data.update(extra)
                (job / name).write_text(json.dumps(data), encoding="utf-8")
            record = hw_scores._verdict_record(hw_scores.verdict_key(job), verdict)
            assert hw_scores._publish_decision_file(hw_scores.decision_path(jid), record)
            seeded.append({
                "kind": "run", "job_id": jid, "repo": "proj", "agent": "glm-worker", "model": "glm-5.3-flash",
                "effort": "high", "task_type": "code", "status": status, "rc": 0 if status == "ok" else 1,
                "effort_match": True, "elapsed_s": elapsed, "answer_chars": 400, "tokens": 100,
                "tokens_source": "reported", "tokens_per_s": 20.0 if verdict == "accept" else 2.0,
            })
    seed(env, seeded)
    records = hw_scores.read_records()
    assert not any(r.get("kind") == "verdict" for r in records)
    scoring = hw_scores.load_scoring()
    scoring["quality_threshold"] = 0.4
    _picked, reason = hw_scores.suggest_choice("code", prefer_speed=True, records=records, scoring=scoring)
    assert "принято 50%" in reason and "скорость" in reason


# --- подсказка: ровно та четвёрка, которую советуем (C4/C5), цепочки (C6), score (S1) ----------


def test_suggest_scores_exact_combo_not_whole_model(env, capsys):
    """C4: оценка для рекомендации берётся по четвёрке агент+модель+уровень+тип,
    а не по модели целиком со всеми агентами и уровнями."""
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 8))
    seed(env, run_records("glm-alt", "glm-5.3-flash", "high", "code", "failed", 8))
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    line = capsys.readouterr().out.strip()
    assert "агент=glm-worker" in line
    assert "модель=glm-5.3-flash" in line  # 1.0 по его связке, а не 0.5 по модели целиком
    assert "оценка 1.00" in line


def test_suggest_combo_low_data_falls_back_to_model_score_with_note(env, capsys):
    """C4: у четвёрки мало данных — подстраховка оценкой модели в целом с пометкой в причине."""
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 2))
    seed(env, run_records("glm-alt", "glm-5.3-flash", "high", "code", "ok", 6))
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=glm-5.3-flash" in line
    assert "в целом" in line  # подстраховка видна в причине
    assert "n=2 < 5" in line


def test_suggest_refuses_when_rung_has_no_agent(env, tmp_path, monkeypatch, capsys):
    """C5: запасной вариант не выдаёт агент=None — для ступени без агента нужной роли
    понятный отказ с кодом 2."""
    roster = tmp_path / "no-agent-roster.yaml"
    roster.write_text(
        ROSTER.replace("check: [glm-5.3-flash, gpt-6.1-terra]", "check: [glm-5.3-flash]"),
        encoding="utf-8",
    )  # у glm-моделей агенты только worker, а check требует reviewer
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    assert hw_run.main(["suggest", "--task-type", "check"]) == 2
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["status"] == "refused"
    assert "агент=None" not in refusal["reason"]


def test_suggest_accepts_task_mode_implementation_flag(env, tmp_path, monkeypatch, capsys):
    """--task-mode у suggest — совместимый флаг с hw-run task: implementation ничего
    не меняет, подсказка та же, что без него; review с ревью-типом тоже принимается."""
    _review_roster(tmp_path, monkeypatch)  # лестница review нужна только для принятия review
    assert hw_run.main(["suggest", "--task-type", "code", "--task-mode", "implementation"]) == 0
    with_mode = capsys.readouterr().out
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    assert with_mode == capsys.readouterr().out  # та же связка, тот же текст
    assert hw_run.main(["suggest", "--task-type", "review", "--task-mode", "review"]) == 0
    assert "агент=" in capsys.readouterr().out


def test_suggest_refuses_task_mode_conflicts(env, capsys):
    """--task-mode review при типе правок и implementation при ревью-типе — явный
    отказ (код 2) с текстом того же правила, что у запуска задачи; до подбора, базового
    ростера хватает."""
    assert hw_run.main(["suggest", "--task-type", "code", "--task-mode", "review"]) == 2
    refusal = json.loads(capsys.readouterr().out)
    assert "ревью идёт в режиме review" in refusal["reason"]
    assert hw_run.main(["suggest", "--task-type", "large", "--task-mode", "review"]) == 2
    capsys.readouterr()
    assert hw_run.main(["suggest", "--task-type", "review", "--task-mode", "implementation"]) == 2
    refusal = json.loads(capsys.readouterr().out)
    assert "ревью идёт в режиме review" in refusal["reason"]
    assert hw_run.main(["suggest", "--task-type", "check", "--task-mode", "implementation"]) == 2
    assert hw_run.main(["suggest", "--kind", "review", "--task-mode", "implementation"]) == 2


def test_chain_iterations_count_to_accepting_combo(env):
    """C6: при эскалации возвраты остаются на своих связках, итог считается по цепочке
    целиком и относится к связке, которая дала accept."""
    now = time.time()
    seed(env, [
        {"kind": "verdict", "job_id": "j1", "repo": "proj", "agent": "glm-worker",
         "model": "glm-5.3-flash", "effort": "high", "task_type": "code",
         "verdict": "return", "owner": None, "chain": "chain-9", "ts": now},
        {"kind": "verdict", "job_id": "j2", "repo": "proj", "agent": "terra-worker",
         "model": "gpt-6.1-terra", "effort": "max", "task_type": "code",
         "verdict": "return", "owner": None, "chain": "chain-9", "ts": now},
        {"kind": "verdict", "job_id": "j3", "repo": "proj", "agent": "terra-worker",
         "model": "gpt-6.1-terra", "effort": "max", "task_type": "code",
         "verdict": "accept", "owner": None, "chain": "chain-9", "ts": now},
    ])
    data = hw_scores.cmd_stats(as_json=True)
    rows = {row["key"]: row for row in data["keys"]}
    # 2 возврата по цепочке + принятая попытка — на связке, которая дала accept
    assert rows["terra-worker/gpt-6.1-terra/max/code"]["mean_iterations"] == pytest.approx(3.0)
    assert rows["glm-worker/glm-5.3-flash/high/code"]["mean_iterations"] is None


def chain_records(agent, model, task_type, chains, rounds, *, effort="high", accept=True, ts=None,
                  chained=True):
    """Цепочки с прогонами: chains цепочек по rounds заданий одной задачи (task_id),
    вердикты — с общим chain; последний круг accept (accept=True), остальные return;
    accept=False — цепочка без принятия. Цена принятого: rounds попыток на цепочку.
    chained=False — вердикты без общего chain (форма --reviews, #663): попытка задачи —
    своя цепочка, цена от этого меняться не должна (круг 2, двойной учёт)."""
    out = []
    for i in range(chains):
        for j in range(rounds):
            jid = f"job-{agent}-{i:02d}-{j}"
            out.append({"kind": "run", "job_id": jid, "task_id": f"task-{agent}-{i:02d}",
                        "repo": "proj", "agent": agent, "model": model, "effort": effort,
                        "task_type": task_type, "status": "ok", "rc": 0, "effort_match": True,
                        "elapsed_s": 10.0, **({"ts": ts} if ts is not None else {})})
            verdict = "accept" if accept and j == rounds - 1 else "return"
            out.append({"kind": "verdict", "job_id": jid,
                        "chain": f"chain-{agent}-{i:02d}" if chained else None,
                        "repo": "proj", "agent": agent, "model": model, "effort": effort,
                        "task_type": task_type, "verdict": verdict, "owner": None,
                        "source": None if chained else "review",
                        **({"ts": ts} if ts is not None else {})})
    return out


def test_attempts_per_accepted_counts_rounds_and_open_chains():
    """Цена принятого результата (04.12.2026): попытки — задания ключа в цепочке
    (вердикт или task_id-связанный прогон, сбойный включительно); цепочка без accept
    добавляет попытки и не добавляет принятия; цепочек меньше min_samples или принятых
    нет — None, никогда 0."""
    now = time.time()

    def run(jid, task, status="ok"):
        return {"kind": "run", "ts": now, "job_id": jid, "task_id": task, "repo": "proj",
                "agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
                "task_type": "code", "status": status, "rc": 0 if status == "ok" else 1,
                "effort_match": True, "elapsed_s": 10.0}

    def verdict(jid, chain, verdict_):
        return {"kind": "verdict", "ts": now, "job_id": jid, "chain": chain, "repo": "proj",
                "agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
                "task_type": "code", "verdict": verdict_, "owner": None}

    key = ("glm-worker", "glm-5.3-flash", "high", "code")
    records = [  # c1: возврат, сбойная попытка без вердикта (task_id), accept — 3 попытки;
        run("j1", "t1"), run("j2", "t1"), run("j3", "t1", status="failed"),
        verdict("j1", "c1", "return"), verdict("j2", "c1", "accept"),
        run("j4", "t2"), verdict("j4", "c2", "return"),  # открытая цепочка — попытка без принятия
    ]
    price, _ = hw_scores.attempts_per_accepted(records, 14, 2)
    assert price[key] == pytest.approx(4.0)  # (3 + 1) попытки на 1 принятую цепочку
    assert hw_scores.attempts_per_accepted(records, 14, 3)[0][key] is None  # цепочек меньше порога
    open_only = []  # 5 цепочек с попытками и без единого accept — неизвестно, не 0
    for i in range(5):
        open_only += [run(f"k{i}", f"u{i}"), verdict(f"k{i}", f"o{i}", "return")]
    assert list(hw_scores.attempts_per_accepted(open_only, 14, 5)[0].values()) == [None]


def test_attempts_per_accepted_without_chain_counts_attempt_once():
    """Круг 2, блокирующая находка ревью: вердикты --reviews пишутся без chain, и у
    задачи «возврат → принятый повтор» попытки лежат в разных цепочках. Задание со
    своим вердиктом уже в цепочке этого вердикта и через task_id второй раз не
    считается: 5 таких задач — цена 2, а не 4."""
    now = time.time()
    records = chain_records("glm-worker", "glm-5.3-flash", "code", 5, 2, chained=False, ts=now)
    key = ("glm-worker", "glm-5.3-flash", "high", "code")
    assert hw_scores.attempts_per_accepted(records, 14, 5, now=now)[0][key] == pytest.approx(2.0)


def test_attempts_per_accepted_verdictless_run_joins_one_chain():
    """Круг 2, тот же класс (двойной учёт): задача с вердиктами в разных цепочках (без
    общего chain) и со сбоем без вердикта — сбой считается одной попыткой (в цепочку
    ближайшего предшествующего вердикта, раньше всех — первого после), не в каждую."""
    now = time.time()

    def run(jid, status="ok"):
        return {"kind": "run", "ts": now, "job_id": jid, "task_id": "t", "repo": "proj",
                "agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
                "task_type": "code", "status": status, "rc": 0 if status == "ok" else 1,
                "effort_match": True, "elapsed_s": 10.0}

    def verdict(jid, verdict_):
        return {"kind": "verdict", "ts": now, "job_id": jid, "chain": None, "repo": "proj",
                "agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
                "task_type": "code", "verdict": verdict_, "owner": None, "source": "review"}

    key = ("glm-worker", "glm-5.3-flash", "high", "code")
    records = [  # задача t: сбой без вердикта, возврат, принятый повтор — 3 попытки, 1 принятие
        run("x", status="failed"), run("a"), verdict("a", "return"),
        run("b"), verdict("b", "accept"),
    ]
    assert hw_scores.attempts_per_accepted(records, 14, 2, now=now)[0][key] == pytest.approx(3.0)


def test_attempts_per_accepted_pr_merge_chain_and_review_stay_one_chain():
    """Круг 3, блокирующая находка ревью: свёртка pr_merge пишет chain, позднейший вердикт
    ревью (--reviews) — без chain, для того же job_id. Раньше записи разноси один прогон по
    двум цепочкам и при минимуме в две цепочки расчёт выдавал 2.0; теперь задание — одна
    цепочка и один исход (ревью главнее свёртки): попытка одна, принятия нет — цена
    неизвестна и при min_samples=1 (исход — возврат, не accept), не только при 2."""
    k = {"agent": "alice", "model": "demo", "effort": "high", "task_type": "code",
         "repo": "example.invalid", "job_id": "a", "ts": 100}
    records = [  # как в находке ревью на prev-rev: run задачи t, свёртка с chain, ревью без
        dict(k, kind="run", task_id="t"),
        dict(k, kind="verdict", chain="t", source="pr_merge", verdict="accept"),
        dict(k, kind="verdict", chain=None, source="review", verdict="return"),
    ]
    key = ("alice", "demo", "high", "code")
    assert hw_scores.attempts_per_accepted(records, 14, 2, 100)[0][key] is None
    assert hw_scores.attempts_per_accepted(records, 14, 1, 100)[0][key] is None


def test_attempts_per_accepted_two_models_keep_prices_after_round_3():
    """Круг 3 не меняет цену обычных данных (круг 2): у demo 5 задач по 2 попытки без
    общего chain — цена 2.0, у demo-plus 5 задач по 1 — 1.0."""
    now = time.time()
    records = (chain_records("alice", "demo", "code", 5, 2, chained=False, ts=now)
               + chain_records("bob", "demo-plus", "code", 5, 1, chained=False, ts=now))
    price, _ = hw_scores.attempts_per_accepted(records, 14, 5, now=now)
    assert price[("alice", "demo", "high", "code")] == pytest.approx(2.0)
    assert price[("bob", "demo-plus", "high", "code")] == pytest.approx(1.0)


def test_attempts_per_accepted_ambiguous_job_is_excluded():
    """Круг 3: вердикты одного задания с двумя разными chain — задание двусмысленно,
    исключается и считается неизвестным: ни попытки, ни принятия ни в одной цепочке.
    Два чистых принятых задания — цена 1.0 (с двусмысленным внутри было бы 4/3)."""
    now = time.time()

    def run(jid):
        return {"kind": "run", "ts": now, "job_id": jid, "task_id": "t", "repo": "proj",
                "agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
                "task_type": "code", "status": "ok", "rc": 0, "effort_match": True,
                "elapsed_s": 10.0}

    def verdict(jid, chain, verdict_):
        return {"kind": "verdict", "ts": now, "job_id": jid, "chain": chain, "repo": "proj",
                "agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
                "task_type": "code", "verdict": verdict_, "owner": None}

    key = ("glm-worker", "glm-5.3-flash", "high", "code")
    records = [  # m — вердикты в двух цепочках: исключено; a и b — чистые принятия
        run("m"), verdict("m", "c1", "accept"), verdict("m", "c2", "return"),
        run("a"), verdict("a", "c3", "accept"),
        run("b"), verdict("b", "c4", "accept"),
    ]
    assert hw_scores.attempts_per_accepted(records, 14, 2, now=now)[0][key] == pytest.approx(1.0)


def test_attempts_per_accepted_pr_merge_accept_is_the_jobs_outcome():
    """Исход задания без вердикта ревью/ручного score — свёртка pr_merge (та же очерёдность,
    что решение круга): «влито» считается принятием, цепочка не теряет исход и цена не
    становится неизвестной — на живом журнале принятия почти все такие."""
    now = time.time()
    records = []
    for jid, chain, verdict_ in (("p1", "pc1", "accept"), ("p2", "pc2", "accept")):
        records.append({"kind": "run", "ts": now, "job_id": jid, "task_id": f"t-{jid}",
                        "repo": "proj", "agent": "glm-worker", "model": "glm-5.3-flash",
                        "effort": "high", "task_type": "code", "status": "ok", "rc": 0,
                        "effort_match": True, "elapsed_s": 10.0})
        records.append({"kind": "verdict", "ts": now, "job_id": jid, "chain": chain,
                        "repo": "proj", "agent": "glm-worker", "model": "glm-5.3-flash",
                        "effort": "high", "task_type": "code", "verdict": verdict_,
                        "owner": None, "source": "pr_merge"})
    key = ("glm-worker", "glm-5.3-flash", "high", "code")
    assert hw_scores.attempts_per_accepted(records, 14, 2, now=now)[0][key] == pytest.approx(1.0)


def test_attempts_per_accepted_corrupt_decision_file_excludes_job(monkeypatch):
    """#754: нечитаемый файл решения — исход задания неизвестен: задание выпадает из цены
    (не попытка и не принятие, никогда 0), цена остального не ломается. Файл решения сам
    по-прежнему ошибка: effective_verdict для stats/решения не откатывается."""
    now = time.time()

    def verdict(jid, chain, verdict_):
        return {"kind": "verdict", "ts": now, "job_id": jid, "chain": chain, "repo": "proj",
                "agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
                "task_type": "code", "verdict": verdict_, "owner": None}

    key = ("glm-worker", "glm-5.3-flash", "high", "code")
    records = [verdict("j1", "c1", "return"), verdict("j2", "c1", "accept")]
    # контроль: файла решения нет, журнальный вердикт — исход: 2 попытки на 1 принятие
    monkeypatch.setattr(hw_scores, "decision_path", lambda job_id: Path(__file__).parent / "no-such-decision.json")
    price, unreadable = hw_scores.attempts_per_accepted(records, 14, 1, now=now)
    assert price[key] == pytest.approx(2.0) and not unreadable
    # оба файла нечитаемы: задания не попытки и не принятия — цены нет, неизвестно, не 0
    monkeypatch.setattr(hw_scores, "decision_path", lambda job_id: Path(__file__))
    price, unreadable = hw_scores.attempts_per_accepted(records, 14, 1, now=now)
    assert price == {} and unreadable == {"j1", "j2"}
    # валидное задание рядом не страдает: его попытка считается, нечитаемое — нет (2.0, не 3.0)
    records.append(verdict("j3", "c1", "accept"))
    monkeypatch.setattr(hw_scores, "decision_path",
                        lambda job_id: Path(__file__) if job_id == "j3"
                        else Path(__file__).parent / "no-such-decision.json")
    price, unreadable = hw_scores.attempts_per_accepted(records, 14, 1, now=now)
    assert price[key] == pytest.approx(2.0) and unreadable == {"j3"}
    monkeypatch.setattr(hw_scores, "decision_path", lambda job_id: Path(__file__))
    with pytest.raises(hw_scores.ScoresError, match="повреждён"):
        hw_scores.effective_verdict("j2", [])


def test_suggest_survives_corrupt_decision_file(env):
    """#754: битый файл решения старого задания не роняет suggest — исход того задания
    неизвестен, подсказка продолжает и называет число нечитаемых файлов."""
    hw_scores.scores_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 2))
    seed(env, [{"kind": "verdict", "ts": 100.0, "job_id": "job-old", "chain": None,
                "repo": "proj", "agent": "glm-worker", "model": "glm-5.3-flash",
                "effort": "high", "task_type": "code", "verdict": "accept", "owner": None}])
    hw_scores.decision_path("job-old").write_text("{битый json", encoding="utf-8")
    scoring = hw_scores.load_scoring()
    picked, reason = hw_scores.suggest_choice("code", scoring=scoring, records=hw_scores.read_records())
    assert picked[:2] == ("glm-worker", "glm-5.3-flash")
    assert "нечитаемо: 1" in reason


def test_attempts_per_accepted_fresh_verdict_of_unreadable_job_keeps_price(monkeypatch):
    """#754, круг 2: свежий журнальный вердикт задания с нечитаемым решением не меняет
    ни вес, ни время цепочки: цена до и после такого вердикта одинакова. Принятая цепочка
    суточной давности (вес 0.5 при полураспаде 1 сутки) и открытая рядом; вес принятой
    вырос бы с 0.5 до 1.0, если бы свежий вердикт считался в её времени."""

    def verdict(jid, chain, verdict_, ts):
        return {"kind": "verdict", "ts": ts, "job_id": jid, "chain": chain, "repo": "proj",
                "agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
                "task_type": "code", "verdict": verdict_, "owner": None}

    key = ("glm-worker", "glm-5.3-flash", "high", "code")
    records = [
        verdict("a1", "c1", "accept", 0.0),
        verdict("b1", "c2", "return", 0.0), verdict("b2", "c2", "return", 0.0),
    ]
    price, unreadable = hw_scores.attempts_per_accepted(records, 1, 1, now=86400.0)
    assert price[key] == pytest.approx(3.0) and not unreadable
    # свежий вердикт нечитаемого задания в принятой цепочке: записи задания не участвуют
    # вовсе — цена та же (3), неизвестное названо
    records.append(verdict("u1", "c1", "return", 86400.0))
    monkeypatch.setattr(hw_scores, "decision_path",
                        lambda job_id: Path(__file__) if job_id == "u1"
                        else Path(__file__).parent / "no-such-decision.json")
    price, unreadable = hw_scores.attempts_per_accepted(records, 1, 1, now=86400.0)
    assert price[key] == pytest.approx(3.0) and unreadable == {"u1"}


def test_suggest_ignores_unreadable_job_return(env):
    """#754, круг 2: журнальный возврат задания с нечитаемым решением не снижает оценку
    качества: suggest_choice выбирает ту же связку, что без него, и называет в причине
    число нечитаемых файлов. 4 принятия против 1 возврата — 0.80 ≥ порога; лишний возврат
    дал бы 0.67 < 0.7 и уводил бы подсказку на следующую ступень."""
    hw_scores.scores_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    def verdict(jid, verdict_):
        return {"kind": "verdict", "ts": time.time(), "job_id": jid, "chain": None,
                "repo": "proj", "agent": "glm-worker", "model": "glm-5.3-flash",
                "effort": "high", "task_type": "code", "verdict": verdict_, "owner": None}

    seed(env, [verdict(f"job-{i}", "accept") for i in range(4)] + [verdict("job-4", "return")])
    scoring = hw_scores.load_scoring()
    base, _ = hw_scores.suggest_choice("code", scoring=scoring, records=hw_scores.read_records())
    assert base[:2] == ("glm-worker", "glm-5.3-flash")
    seed(env, [verdict("job-bad", "return")])
    hw_scores.decision_path("job-bad").write_text("{битый demo json", encoding="utf-8")
    picked, reason = hw_scores.suggest_choice("code", scoring=scoring,
                                              records=hw_scores.read_records())
    assert picked == base
    assert "нечитаемо: 1" in reason


def test_stats_excludes_unreadable_job(env):
    """#754, круг 2: задание с нечитаемым решением исключено из stats: ни падения, ни
    вклада его записей (вердикт и прогон) в оценку, долю ПРИНЯТО и счётчик вердиктов
    по источникам."""
    hw_scores.scores_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    def verdict(jid, verdict_):
        return {"kind": "verdict", "ts": time.time(), "job_id": jid, "chain": None,
                "repo": "proj", "agent": "glm-worker", "model": "glm-5.3-flash",
                "effort": "high", "task_type": "code", "verdict": verdict_, "owner": None}

    seed(env, [verdict(f"job-ok-{i}", "accept") for i in range(5)])
    seed(env, [verdict("job-bad", "return")])
    seed(env, [{"kind": "run", "job_id": "job-bad", "repo": "proj",
                "agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
                "task_type": "code", "status": "ok", "rc": 0, "effort_match": True,
                "elapsed_s": 10.0}])
    hw_scores.decision_path("job-bad").write_text("{битый demo json", encoding="utf-8")
    scoring = hw_scores.load_scoring()
    data = hw_scores.compute_stats(hw_scores.read_records(), scoring)
    row = next(row for row in data["keys"] if row["key"] == "glm-worker/glm-5.3-flash/high/code")
    assert row["n"] == 5 and row["score"] == 1.0 and row["accept_share"] == 1.0
    assert data["verdict_sources"] == {"manual": 5}


def test_suggest_deeply_nested_decision_file_is_unreadable(env):
    """#754, круг 3: глубоко вложенный JSON файла решения (в пределах 64 КиБ) — тоже
    нечитаемое решение: разбора не бывает (RecursionError), suggest_choice не падает,
    задание отфильтровано и названо в причине."""
    hw_scores.scores_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    def verdict(jid, verdict_):
        return {"kind": "verdict", "ts": time.time(), "job_id": jid, "chain": None,
                "repo": "proj", "agent": "glm-worker", "model": "glm-5.3-flash",
                "effort": "high", "task_type": "code", "verdict": verdict_, "owner": None}

    seed(env, [verdict(f"job-{i}", "accept") for i in range(4)])
    scoring = hw_scores.load_scoring()
    base, _ = hw_scores.suggest_choice("code", scoring=scoring, records=hw_scores.read_records())
    seed(env, [verdict("job-deep", "return")])
    hw_scores.decision_path("job-deep").write_text("[" * 30_000 + "]" * 30_000, encoding="utf-8")
    picked, reason = hw_scores.suggest_choice("code", scoring=scoring,
                                              records=hw_scores.read_records())
    assert picked == base
    assert "нечитаемо: 1" in reason


def make_job_request(env, job_id="job-x9", **overrides) -> Path:
    """Задание с правкой полей квитанции — для проверок отказа score (S1)."""
    job = Path(os.environ["HW_RUN_JOBS"]) / job_id
    job.mkdir(parents=True)
    request = {
        "agent": "glm-worker", "requested_model": None, "resolved_model_id": "glm-5.3-flash",
        "effort": "high", "task_mode": "review", "task_type": "review",
        "workdir": str(Path(os.environ["HW_RUN_JOBS"])),
    }
    request.update(overrides)
    (job / "request.json").write_text(json.dumps(request), encoding="utf-8")
    (job / "result.json").write_text(json.dumps({"job_id": job_id}), encoding="utf-8")
    return job


def test_score_refuses_agent_with_control_characters(env, capsys):
    """S1: agent/model/effort из квитанции пишутся только если проходят регулярку C3 —
    переводы строк, ESC и тексты в хранилище не попадают."""
    make_job_request(env, agent="glm-worker\n\x1b[31mevil")
    assert hw_run.main(["score", "job-x9", "--verdict", "accept"]) == 2
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["status"] == "refused"
    assert not scores_file().exists()  # ничего не записано


def test_score_refuses_agent_outside_roster(env, capsys):
    make_job_request(env, agent="no-such-agent")
    assert hw_run.main(["score", "job-x9", "--verdict", "accept"]) == 2
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["status"] == "refused"
    assert not scores_file().exists()


def test_score_refuses_model_outside_roster(env, capsys):
    make_job_request(env, requested_model="ghost-model")
    assert hw_run.main(["score", "job-x9", "--verdict", "accept"]) == 2
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["status"] == "refused"
    assert not scores_file().exists()


def test_score_refuses_model_or_effort_from_another_agent(env, capsys):
    make_job_request(env, agent="glm-worker", requested_model="deepseek-flash", effort="high")
    assert hw_run.main(["score", "job-x9", "--verdict", "accept"]) == 2
    request = Path(os.environ["HW_RUN_JOBS"]) / "job-x9" / "request.json"
    data = json.loads(request.read_text())
    data.update(requested_model="glm-5.3-flash", effort="max")
    request.write_text(json.dumps(data))
    assert hw_run.main(["score", "job-x9", "--verdict", "accept"]) == 2
    assert not scores_file().exists()


def test_score_refuses_unknown_effort(env, capsys):
    make_job_request(env, effort="banana")
    assert hw_run.main(["score", "job-x9", "--verdict", "accept"]) == 2
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["status"] == "refused"
    assert not scores_file().exists()


def test_score_accepts_valid_receipt(env, capsys):
    job = make_job_request(env)
    (job / "result.json").write_text(json.dumps({"task_type": "review"}))
    assert hw_run.main(["score", "job-x9", "--verdict", "accept"]) == 0
    records = read_records()
    assert len(records) == 1
    assert records[0]["agent"] == "glm-worker" and records[0]["model"] == "glm-5.3-flash"


def test_stats_output_escapes_control_characters():
    """S1 (защита глубины): вывод stats экранирует управляющие символы ключей и имён."""
    data = {
        "keys": [{
            "key": "bad\nagent/model/high/code", "n": 1, "score": None, "low_data": True,
            "median_elapsed_s": None, "p90_elapsed_s": None, "median_tokens_per_s": None,
            "tokens_estimated": False, "accept_share": None, "accept_per_hour": None,
            "mean_iterations": None,
        }],
        "shares": [{"model": "m\x1b[31model", "actual": None, "target": None}],
        "signal": None,
    }
    text = hw_scores.render_stats(data)
    assert "\\n" in text and "\\x1b" in text  # управляющие символы экранированы
    assert "\x1b" not in text


# --- подсказка ----------------------------------------------------------------------------------


def test_suggest_recommends_scoring_cheap_model(env, capsys):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 8))
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    line = capsys.readouterr().out.strip()
    assert "агент=glm-worker" in line
    assert "модель=glm-5.3-flash" in line
    assert "уровень=high" in line  # наибольший из efforts для code
    assert "оценка" in line


def test_suggest_all_below_threshold_picks_strongest(env, capsys):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "failed", 8))
    seed(env, run_records("deepseek-worker", "deepseek-flash", "high", "code", "failed", 8))
    seed(env, run_records("terra-worker", "gpt-6.1-terra", "max", "code", "failed", 8))
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=gpt-6.1-terra" in line
    assert "сильнейшая" in line


def test_suggest_low_data_stays_cheap(env, capsys):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "failed", 2))
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=glm-5.3-flash" in line  # малая выборка не повод эскалировать
    assert "мало данных" in line


def test_suggest_speed_ignores_zero_and_respects_returns(env, capsys):
    records = run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 5)
    for record in records:
        record.update(elapsed_s=0, tokens_source="reported")
    seed(env, records)
    seed(env, verdict_records("glm-worker", "glm-5.3-flash", "high", "code", accepts=5, returns_=0))
    assert hw_run.main(["suggest", "--task-type", "code", "--prefer-speed"]) == 0
    capsys.readouterr()
    for record in records:
        record["elapsed_s"] = 1
    seed(env, records)
    assert hw_run.main(["suggest", "--task-type", "code", "--prefer-speed", "--returns", "2"]) == 0
    assert "модель=deepseek-flash" in capsys.readouterr().out


def test_suggest_returns_two_skips_cheap_rung(env, capsys):
    assert hw_run.main(["suggest", "--task-type", "code", "--returns", "2"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=deepseek-flash" in line  # следующая по лестнице после дешёвой
    assert "уровень=low" not in line  # для code берётся наибольший уровень
    assert "уровень=high" in line


def test_suggest_skips_ladder_model_missing_from_roster(env, capsys):
    # ghost-model первый в лестнице code, но его нет ни в одном hw_run.models
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    captured = capsys.readouterr()  # один снимок: и строка подсказки, и предупреждения
    assert "ghost-model" not in captured.out
    assert "модель=glm-5.3-flash" in captured.out
    assert "ghost-model" in captured.err  # предупреждение о пропуске


def test_suggest_check_takes_lowest_effort_and_reviewer_role(env, capsys):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "low", "check", "ok", 8))
    assert hw_run.main(["suggest", "--task-type", "check"]) == 0
    line = capsys.readouterr().out.strip()
    assert "уровень=low" in line  # для check — наименьший из efforts


def test_suggest_never_advises_max_unless_sole_level(env, tmp_path, monkeypatch, capsys):
    """#664: подсказка выбирает уровень через default_effort_level
    (high или наибольший ниже max и ultra). Модель только с max не печатает «уровень=max»:
    уровень пустой, в причине пометка «только явно». check оставляет наименьший не-max."""
    import yaml

    # 1. В базовом ROSTER у gpt-6.1-terra уровни {low, high, max}: suggest на неё советует high, не max
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "failed", 8))
    seed(env, run_records("deepseek-worker", "deepseek-flash", "high", "code", "failed", 8))
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=gpt-6.1-terra" in line and "уровень=high" in line
    assert "уровень=max" not in line

    # 2. Без high ({low, medium, max}) берётся наибольший ниже max (medium), для check — low
    roster = yaml.safe_load(ROSTER)
    terra_spec = roster["models"][3]["hw_run"]["models"]["gpt-6.1-terra"]
    terra_spec["efforts"] = {"low": "low", "medium": "medium", "max": "max"}
    roster["scoring"]["ladder"]["review"] = ["gpt-6.1-terra"]
    roster["scoring"]["ladder"]["large"] = ["gpt-6.1-terra"]
    roster_path = tmp_path / "no-high-roster.yaml"
    roster_path.write_text(yaml.safe_dump(roster), encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster_path))
    for kind in ("code", "large", "review"):
        assert hw_run.main(["suggest", "--task-type", kind]) == 0
        out = capsys.readouterr().out.strip()
        assert "модель=gpt-6.1-terra" in out and "уровень=medium" in out, (kind, out)
    assert hw_run.main(["suggest", "--task-type", "check"]) == 0
    assert "уровень=low" in capsys.readouterr().out

    # 3. Модель только с max: не рекомендация «уровень=max», а пустой уровень и «только явно»
    terra_spec["efforts"] = {"max": "max"}
    roster_path.write_text(yaml.safe_dump(roster), encoding="utf-8")
    assert hw_run.main(["suggest", "--task-type", "review"]) == 0
    sole_out = capsys.readouterr().out.strip()
    assert "уровень=max" not in sole_out and "уровень=-" in sole_out and "только явно" in sole_out



def test_suggest_never_names_model_outside_roster(env):
    config = hw_scores.load_scoring()
    assert "ghost-model" not in config["ladder"]["code"]  # отфильтрована при загрузке
    for models in config["ladder"].values():
        assert all(name in ("glm-5.3-flash", "deepseek-flash", "gpt-6.1-terra") for name in models)


# --- цена принятого результата в подсказке (04.12.2026) -----------------------------------------


def test_suggest_price_skips_cheap_step_with_rework(env, capsys):
    """Контрольная пара (один тип и риск): дешёвая ступень прошла порог качества, но
    попыток на принятую у неё 3 против 1 у следующей (разница 2 > допуска 1) — подсказка
    берёт следующую; пометка о пропуске видна в причине."""
    seed(env, chain_records("glm-worker", "glm-5.3-flash", "code", 5, 3))  # 3 попытки на принятую
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 6))  # качество ≥ порога
    seed(env, chain_records("deepseek-worker", "deepseek-flash", "code", 5, 1))  # 1 попытка
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=deepseek-flash" in line
    assert "агент=deepseek-worker" in line
    assert "пропущена по цене" in line
    assert "3.0 против 1.0" in line


def test_suggest_price_keeps_cheap_step_at_equal_price(env, capsys):
    """Те же данные при 1 попытке на принятую у дешёвой ступени: разница 0 — порядок
    лестницы сохранён, в причине видны обе цены и допуск."""
    seed(env, chain_records("glm-worker", "glm-5.3-flash", "code", 5, 1))
    seed(env, chain_records("deepseek-worker", "deepseek-flash", "code", 5, 1))
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=glm-5.3-flash" in line
    assert "агент=glm-worker" in line
    assert "разница не больше допуска" in line


def test_suggest_price_without_chain_keeps_step_at_margin(env, capsys):
    """Круг 2, блокирующая находка ревью: вердикты --reviews без chain не удваивают
    попытки — у дешёвой ступени цена 2 против 1 при допуске 1 (разница равна допуску,
    не больше), ступень не пропускается и подсказка её не повышает."""
    seed(env, chain_records("glm-worker", "glm-5.3-flash", "code", 5, 2, chained=False))  # цена 2
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 6))  # качество
    seed(env, chain_records("deepseek-worker", "deepseek-flash", "code", 5, 1, chained=False))  # цена 1
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=glm-5.3-flash" in line
    assert "агент=glm-worker" in line
    assert "пропущена по цене" not in line
    assert "2.0 против 1.0" in line


def test_suggest_price_never_zero_without_accepted_chains(env, capsys):
    """Маршрут с попытками, но без единой принятой цепочки не выигрывает по цене:
    его цена неизвестна (не 0 — ноль выглядел бы дешёвой ценой), дешёвая ступень остаётся."""
    seed(env, chain_records("glm-worker", "glm-5.3-flash", "code", 5, 3))  # цена 3.0
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 6))
    seed(env, chain_records("deepseek-worker", "deepseek-flash", "code", 6, 1, accept=False))  # без принятия
    seed(env, run_records("deepseek-worker", "deepseek-flash", "high", "code", "ok", 9))  # качество ≥ порога
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=glm-5.3-flash" in line
    assert "пропущена по цене" not in line
    assert "данных мало" in line


def test_suggest_price_unknown_below_min_samples_keeps_ladder(env, capsys):
    """Цена неизвестна у любой из сторон (цепочек меньше min_samples) — порядок лестницы
    сохраняется, причина говорит, что данных мало, даже когда у следующей ступени цена
    известна и лучше."""
    seed(env, chain_records("glm-worker", "glm-5.3-flash", "code", 4, 1))  # 4 цепочки < 5
    seed(env, chain_records("deepseek-worker", "deepseek-flash", "code", 5, 1))  # цена 1.0
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=glm-5.3-flash" in line
    assert "данных мало" in line


def test_suggest_price_margin_is_configurable(env, tmp_path, monkeypatch, capsys):
    """rework_margin из roster.yaml: разница 2 при допуске 3 — дешёвая ступень с
    переделками остаётся; в причине подписан сам допуск."""
    roster = tmp_path / "margin-roster.yaml"
    roster.write_text(ROSTER.replace("  half_life_days: 14",
                                      "  half_life_days: 14\n  rework_margin: 3"),
                      encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    seed(env, chain_records("glm-worker", "glm-5.3-flash", "code", 5, 3))
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 6))
    seed(env, chain_records("deepseek-worker", "deepseek-flash", "code", 5, 1))
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=glm-5.3-flash" in line
    assert "допуска 3" in line


def test_stats_attempts_per_accepted_column(env):
    """stats: столбец «поп./прин.» — попытки на принятую по цепочкам; без цепочек —
    неизвестно (прочерк в тексте, None в JSON)."""
    seed(env, chain_records("glm-worker", "glm-5.3-flash", "code", 5, 3))
    seed(env, run_records("terra-worker", "gpt-6.1-terra", "max", "code", "ok", 6))
    data = hw_scores.cmd_stats(as_json=True)
    rows = {row["key"]: row for row in data["keys"]}
    assert rows["glm-worker/glm-5.3-flash/high/code"]["attempts_per_accept"] == pytest.approx(3.0)
    assert rows["glm-worker/glm-5.3-flash/high/code"]["mean_iterations"] == pytest.approx(3.0)
    assert rows["terra-worker/gpt-6.1-terra/max/code"]["attempts_per_accept"] is None  # цепочек нет
    text = hw_scores.render_stats(data)
    assert "поп./прин." in text


# --- CLI ----------------------------------------------------------------------------------------


def test_cli_stats_json(env, capsys):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 6))
    assert hw_run.main(["stats", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["keys"][0]["key"] == "glm-worker/glm-5.3-flash/high/review"
    assert payload["keys"][0]["score"] == pytest.approx(1.0)


def test_cli_stats_text_table(env, capsys):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 2))
    seed(env, run_records("terra-worker", "gpt-6.1-terra", "max", "review", "ok", 8))
    assert hw_run.main(["stats"]) == 0
    out = capsys.readouterr().out
    assert "мало данных" in out
    assert "СИГНАЛ" in out
    assert "доля запусков" in out

def test_missing_scoring_block_refuses(env, tmp_path, monkeypatch, capsys):
    roster = tmp_path / "plain-roster.yaml"
    roster.write_text(ROSTER.split("\nscoring:")[0], encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    assert hw_run.main(["stats"]) == 2
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["status"] == "refused"
    assert hw_run.main(["suggest", "--task-type", "code"]) == 2


# --- скорость -----------------------------------------------------------------------------------


def test_scoring_speed_config_defaults_and_overrides(env, tmp_path, monkeypatch):
    config = hw_scores.load_scoring()  # в фикстуре speed-ключей нет — работают значения по умолчанию
    assert config["quality_threshold"] == 0.7
    assert config["speed_min_samples"] == 5
    assert config["speed_weight"] == 0.3
    roster = tmp_path / "speed-roster.yaml"
    roster.write_text(
        ROSTER.replace(
            "  half_life_days: 14",
            "  half_life_days: 14\n"
            "  quality_threshold: 0.8\n  speed_min_samples: 3\n  speed_weight: 0.5",
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    config = hw_scores.load_scoring()
    assert config["quality_threshold"] == 0.8
    assert config["speed_min_samples"] == 3
    assert config["speed_weight"] == 0.5


PI_USAGE_SCRIPT = """
    echo '{"type":"session","id":"s1"}'
    echo '{"type":"message_end","message":{"role":"assistant","model":"glm-5.3-flash","thinkingLevel":"high","content":[{"type":"text","text":"done"}],"usage":{"output":999,"reasoning":999}}}'
    echo '{"type":"turn_end","message":{"role":"assistant","usage":{"input":10,"output":100,"reasoning":40,"cacheRead":0,"cacheWrite":0,"totalTokens":150}}}'
    echo '{"type":"turn_end","message":{"role":"assistant","usage":{"input":5,"output":10,"reasoning":5,"totalTokens":20}}}'
    echo '{"type":"agent_end"}'
"""


def test_reported_tokens_sum_turn_end_usage_only(env, tmp_path):
    path = env / "pi"
    path.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(PI_USAGE_SCRIPT), encoding="utf-8")
    path.chmod(0o755)
    # правка (worker glm-worker): режим review воркер-only модель не запускает (30.11), счётчик
    # usage от режима не зависит
    result = hw_run.run_task("glm-worker", "hi", timeout_s=10, start_timeout_s=5, write=True, workdir=tmp_path)
    assert result["status"] == "ok"
    record = read_records()[0]
    assert record["tokens_source"] == "reported"
    assert record["tokens"] == 155  # только turn_end: (100+40)+(10+5); usage из message_end не считается
    assert record["tokens_per_s"] == round(155 / result["elapsed_s"], 2)


def test_receipts_and_stdout_reject_unsafe_files(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    stdout = job / "stdout.txt"
    os.mkfifo(stdout)
    previous = signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TimeoutError()))
    signal.alarm(5)
    try:
        assert hw_scores.stdout_output_tokens(job) == (None, False)
        os.mkfifo(job / "result.json")
        assert hw_scores._job_receipts(job) == ({}, {})
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    stdout.unlink()
    stdout.symlink_to(job / "request.json")
    (job / "request.json").write_text('x' * (2 * 1024 * 1024))
    assert hw_scores.stdout_output_tokens(job) == (None, False)
    assert hw_scores._job_receipts(job) == ({}, {})


def test_stdout_tokens_by_format(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    # формат pi: сумма output+reasoning по turn_end.message.usage
    pi_lines = [
        {"type": "session", "id": "s1"},
        {"type": "turn_end", "message": {"usage": {"output": 100, "reasoning": 40, "cacheRead": 7}}},
        {"type": "turn_end", "message": {"usage": {"output": 10, "reasoning": 5}}},
    ]
    (job / "stdout.txt").write_text("\n".join(json.dumps(l) for l in pi_lines) + "\n", encoding="utf-8")
    assert hw_scores.stdout_output_tokens(job) == (155, True)
    # формат opencode: сумма по всем событиям с tokens; битые строки пропускаются
    oc_lines = [
        {"type": "step_finish", "tokens": {"input": 10, "output": 7, "reasoning": 3, "cache": {}}},
        "oops, not json",
        {"type": "step_finish", "tokens": {"input": 1, "output": 2, "reasoning": 0}},
    ]
    (job / "stdout.txt").write_text("\n".join(json.dumps(l) if not isinstance(l, str) else l for l in oc_lines) + "\n", encoding="utf-8")
    assert hw_scores.stdout_output_tokens(job) == (12, True)
    # нет счётчика — (None, ...), дальше estimated
    (job / "stdout.txt").write_text(json.dumps({"type": "agent_end"}) + "\n", encoding="utf-8")
    assert hw_scores.stdout_output_tokens(job)[0] is None
    # нет файла stdout.txt
    assert hw_scores.stdout_output_tokens(tmp_path / "empty") == (None, False)
    # симлинк не читается (O_NOFOLLOW)
    link = tmp_path / "linkjob"
    link.mkdir()
    (link / "stdout.txt").symlink_to(job / "stdout.txt")
    assert hw_scores.stdout_output_tokens(link) == (None, False)


def test_stdout_tokens_stops_at_limit(tmp_path, monkeypatch):
    job = tmp_path / "job"
    job.mkdir()
    lines = [json.dumps({"type": "turn_end", "message": {"usage": {"output": 1, "reasoning": 0}}}) for _ in range(10)]
    (job / "stdout.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(hw_scores, "STDOUT_LIMIT_BYTES", 64)  # файл дочитан не целиком — счётчик неполный
    assert hw_scores.stdout_output_tokens(job) == (None, False)


def test_stats_speed_median_p90_tokens_per_s(env):
    base = run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 6)
    for record, (elapsed, tps) in zip(base, [(10.0, 5.0), (20.0, 10.0), (30.0, 15.0), (40.0, 20.0), (50.0, 25.0), (100.0, 50.0)]):
        record["elapsed_s"] = elapsed
        record["tokens_per_s"] = tps
    base[5]["tokens_source"] = "estimated"  # в выборке есть оценка — в тексте пометка ~
    seed(env, base)
    seed(env, verdict_records("glm-worker", "glm-5.3-flash", "high", "review", accepts=3, returns_=2))
    data = hw_scores.cmd_stats(as_json=True)
    row = data["keys"][0]
    assert row["low_data"] is False
    assert row["median_elapsed_s"] == pytest.approx(35.0)  # (30+40)/2
    assert row["p90_elapsed_s"] == pytest.approx(100.0)  # ближайший ранг: ceil(0.9*6)-1 = 5 → максимум
    assert row["median_tokens_per_s"] == pytest.approx(17.5)  # (15+20)/2
    assert row["tokens_estimated"] is True
    assert row["accept_share"] == pytest.approx(0.6)
    # «скорость к качеству»: 3 принятых / (250 с всех прогонов / 3600) = 43.2 принятых в час
    assert row["accept_per_hour"] == pytest.approx(3 / (250 / 3600))
    text = hw_scores.render_stats(data)
    assert "~18" in text  # медиана ток/с 17.5 с пометкой ~ (есть estimated)
    assert "43.2" in text


def test_stats_speed_low_data_marks_cells(env):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 3))
    data = hw_scores.cmd_stats(as_json=True)
    row = data["keys"][0]
    assert row["low_data"] is True
    assert row["median_elapsed_s"] is None
    assert row["p90_elapsed_s"] is None
    assert row["median_tokens_per_s"] is None
    assert row["accept_per_hour"] is None
    # оценка + 4 скоростных ячейки + строка видов: 3 запуска без work_kind — «неизвестно» тоже мало (#662)
    assert hw_scores.render_stats(data).count("мало данных") == 6


def test_old_records_without_speed_fields_keep_stats_and_suggest_working(env):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "review", "ok", 6, speed=False))
    seed(env, verdict_records("glm-worker", "glm-5.3-flash", "high", "review", accepts=2, returns_=2))
    data = hw_scores.cmd_stats(as_json=True)
    row = data["keys"][0]
    assert row["n"] == 10  # старые записи участвуют в n
    assert row["low_data"] is True
    assert row["median_elapsed_s"] is None  # в метриках скорости старые пропускаются
    assert row["accept_share"] == pytest.approx(0.5)  # но в доле ПРИНЯТО участвуют
    hw_scores.render_stats(data)  # не падает
    assert hw_run.main(["suggest", "--task-type", "check"]) == 0  # не падает


def test_suggest_prefer_speed_never_suggests_below_quality(env, capsys):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 5, elapsed=10.0))
    seed(env, verdict_records("glm-worker", "glm-5.3-flash", "high", "code", accepts=2, returns_=3))  # доля 0.4
    seed(env, run_records("deepseek-worker", "deepseek-flash", "high", "code", "ok", 5, elapsed=100.0))
    seed(env, verdict_records("deepseek-worker", "deepseek-flash", "high", "code", accepts=9, returns_=1))  # 0.9
    assert hw_run.main(["suggest", "--task-type", "code", "--prefer-speed"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=deepseek-flash" in line  # медленная, но выше порога качества
    assert "модель=glm-5.3-flash" not in line  # быструю ниже порога не предлагаем никогда
    assert "скорость" in line


def test_suggest_prefer_speed_picks_fastest_above_quality(env, capsys):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 5, elapsed=10.0))
    seed(env, verdict_records("glm-worker", "glm-5.3-flash", "high", "code", accepts=9, returns_=1))
    seed(env, run_records("deepseek-worker", "deepseek-flash", "high", "code", "ok", 5, elapsed=100.0))
    seed(env, verdict_records("deepseek-worker", "deepseek-flash", "high", "code", accepts=9, returns_=1))
    assert hw_run.main(["suggest", "--task-type", "code", "--prefer-speed"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=glm-5.3-flash" in line  # обе выше порога — выбираем быструю


def test_suggest_prefer_speed_without_candidates_falls_back(env, capsys):
    seed(env, run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 8))  # вердиктов нет — кандидатов нет
    assert hw_run.main(["suggest", "--task-type", "code", "--prefer-speed"]) == 0
    line = capsys.readouterr().out.strip()
    assert "модель=glm-5.3-flash" in line  # обычное поведение suggest
    assert "оценка" in line


def test_sixth_round_no_effort(env):
    import yaml
    roster = yaml.safe_load(ROSTER)
    roster["models"][0]["hw_run"]["models"]["demo-model"] = {"id": "demo-model", "efforts": {}}
    Path(os.environ["HW_RUN_ROSTER"]).write_text(yaml.safe_dump(roster))
    job = Path(os.environ["HW_RUN_JOBS"]) / "no-level"
    job.mkdir(parents=True)
    (job / "result.json").write_text(json.dumps({"agent": "glm-worker", "model_key": "demo-model", "effort": None, "task_type": "code"}))
    assert hw_scores.cmd_score("no-level", "accept")["effort"] is None


def test_no_effort_model_rejects_wrong_native_id(env):
    import yaml
    roster = yaml.safe_load(ROSTER)
    roster["models"][0]["hw_run"]["models"]["demo-model"] = {"id": "demo-native", "efforts": {}}
    Path(os.environ["HW_RUN_ROSTER"]).write_text(yaml.safe_dump(roster))
    job = Path(os.environ["HW_RUN_JOBS"]) / "no-level-conflict"
    job.mkdir(parents=True)
    (job / "result.json").write_text(json.dumps({"agent": "glm-worker", "model_key": "demo-model", "resolved_model_id": "demo-wrong", "effort": None, "task_type": "code"}))
    assert hw_run.main(["score", "no-level-conflict", "--verdict", "accept"]) == 2


def test_sixth_round_tiny_elapsed(env):
    target = scores_file()
    target.parent.mkdir(parents=True, mode=0o700)
    target.parent.chmod(0o700)
    target.write_text('{"ts":100,"kind":"run","elapsed_s":5e-324}\n')
    assert hw_scores.read_records()[0]["elapsed_s"] is None
    assert hw_scores.cmd_stats(as_json=True)["keys"][0]["accept_per_hour"] is None
    scoring = hw_scores.load_scoring(warn=lambda _: None)
    assert hw_scores.compute_stats([{"kind": "run", "ts": 100, "elapsed_s": 5e-324}], scoring)["keys"][0]["accept_per_hour"] is None


def test_sixth_round_run_task_type_wins(env):
    job = make_job_request(env, task_type="review")
    (job / "result.json").write_text(json.dumps({"task_type": "code"}))
    seed(env, [{"ts": 100, "kind": "run", "job_id": "job-x9", "task_type": "large"}])
    assert hw_scores.cmd_score("job-x9", "accept")["task_type"] == "large"


def test_sixth_round_no_trusted_task_type_refused(env):
    make_job_request(env)
    assert hw_run.main(["score", "job-x9", "--verdict", "accept"]) == 2


def test_sixth_round_conflicting_native_id(env):
    import yaml
    roster = yaml.safe_load(ROSTER)
    roster["models"][0]["hw_run"].update(cli="agy", models={"demo-model": {"efforts": {"low": "demo-low", "high": "demo-high"}}})
    Path(os.environ["HW_RUN_ROSTER"]).write_text(yaml.safe_dump(roster))
    job = Path(os.environ["HW_RUN_JOBS"]) / "contradiction"
    job.mkdir(parents=True)
    (job / "result.json").write_text(json.dumps({"agent": "glm-worker", "model_key": "demo-model", "resolved_model_id": "demo-low", "effort": "high", "task_type": "code"}))
    assert hw_run.main(["score", "contradiction", "--verdict", "accept"]) == 2


def test_recovered_model_must_match_native_effort(env):
    import yaml
    roster = yaml.safe_load(ROSTER)
    roster["models"][0]["hw_run"].update(cli="agy", models={"demo-model": {"efforts": {"low": "demo-low", "high": "demo-high"}}})
    Path(os.environ["HW_RUN_ROSTER"]).write_text(yaml.safe_dump(roster))
    job = Path(os.environ["HW_RUN_JOBS"]) / "old-contradiction"
    job.mkdir(parents=True)
    (job / "result.json").write_text(json.dumps({"agent": "glm-worker", "resolved_model_id": "demo-low", "effort": "high", "task_type": "code"}))
    assert hw_run.main(["score", "old-contradiction", "--verdict", "accept"]) == 2


def test_unknown_elapsed_does_not_meet_speed_threshold(env):
    records = run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 5)
    for record in records[:4]:
        record["elapsed_s"] = None
        record["tokens_per_s"] = None
    seed(env, records)
    row = hw_scores.cmd_stats(as_json=True)["keys"][0]
    assert row["low_data"] is True
    assert row["median_elapsed_s"] is None


@pytest.mark.parametrize("prefix", ["", '{"tokens":{"output":100}}\n'])
def test_sixth_round_bad_tokens(env, tmp_path, prefix):
    job = tmp_path / "events"
    job.mkdir()
    (job / "stdout.txt").write_text(prefix + '{"tokens":{"output":1e400}}\n')
    hw_scores.record_run({"job_dir": str(job), "answer": "abcd", "status": "ok"}, tmp_path)
    record = read_records()[0]
    assert record["tokens"] is None and record["tokens_source"] is None


# --- FAIL-03: отказ confinement помнит маршрут ----------------------------------------------------


def _review_roster(tmp_path, monkeypatch):
    """Ростер с лестницей review из двух ступеней, у каждой — свой reviewer-агент."""
    roster = tmp_path / "review-roster.yaml"
    roster.write_text(ROSTER.replace(
        "- id: deepseek-worker\n    can: [worker]",
        "- id: deepseek-worker\n    can: [worker, reviewer]",
    ).replace(
        "check: [glm-5.3-flash, gpt-6.1-terra]",
        "check: [glm-5.3-flash, gpt-6.1-terra]\n    review: [gpt-6.1-terra, deepseek-flash]",
    ), encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    return roster


def _refusal(agent, model, ts, task_type="review"):
    return {"kind": "run", "job_id": None, "repo": "proj", "agent": agent, "model": model,
            "effort": None, "task_type": task_type, "status": "refused",
            "reason": "review refused (confinement: refused)", "ts": ts}


def test_record_refusal_writes_a_run_record_without_a_job(env):
    """FAIL-03: запись отказа — та же форма, что record_run (kind: run), статус refused,
    без ответа и путей; читается назад тем же читателем."""
    hw_scores.record_refusal("terra-worker", "gpt-6.1-terra", "review refused (confinement: refused)")
    [record] = hw_scores.read_records()
    assert record["kind"] == "run" and record["status"] == "refused"
    assert (record["agent"], record["model"], record["task_type"]) == (
        "terra-worker", "gpt-6.1-terra", "review")
    assert record["reason"] == "review refused (confinement: refused)"
    assert "answer" not in record and "elapsed_s" not in record


def test_suggest_skips_a_route_refused_after_its_last_success(env, tmp_path, monkeypatch, capsys):
    """FAIL-03: у маршрута последняя запись — отказ confinement без успеха после него:
    подсказка review берёт следующую ступень лестницы; после успешного прогона маршрут
    возвращается; implementation отказ review не замечает."""
    _review_roster(tmp_path, monkeypatch)
    now = time.time()
    seed(env, [
        *run_records("terra-worker", "gpt-6.1-terra", "high", "review", "ok", 1, ts=now - 100),
        _refusal("terra-worker", "gpt-6.1-terra", now - 10),
    ])
    assert hw_run.main(["suggest", "--task-type", "review"]) == 0
    line = capsys.readouterr().out.strip()
    assert "агент=deepseek-worker" in line and "модель=deepseek-flash" in line
    seed(env, run_records("terra-worker", "gpt-6.1-terra", "high", "review", "ok", 1, ts=now))
    assert hw_run.main(["suggest", "--task-type", "review"]) == 0
    line = capsys.readouterr().out.strip()
    assert "агент=terra-worker" in line and "модель=gpt-6.1-terra" in line
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    assert "агент=terra-worker" not in capsys.readouterr().out  # code — своя лестница, отказ review не при чём


def test_pick_agent_skips_refused_route_and_keeps_implementation(env):
    """FAIL-03 (unit): pick_agent_and_effort с записями не советует маршрут после отказа
    без успеха; для code тот же маршрут остаётся кандидатом."""
    spec = {"efforts": {"low": "m-low", "high": "m-high"}}
    entries = [
        {"id": "rev-a", "can": ["worker", "reviewer"], "priority": {"reviewer": 1, "worker": 1},
         "hw_run": {"cli": "pi", "models": {"m": dict(spec)}}},
        {"id": "rev-b", "can": ["worker", "reviewer"], "priority": {"reviewer": 2, "worker": 2},
         "hw_run": {"cli": "pi", "models": {"m": dict(spec)}}},
    ]
    refused = [_refusal("rev-a", "m", time.time())]
    assert hw_scores.pick_agent_and_effort(entries, "m", "review", records=refused) == ("rev-b", "high")
    assert hw_scores.pick_agent_and_effort(entries, "m", "check", records=refused) == ("rev-b", "low")
    assert hw_scores.pick_agent_and_effort(entries, "m", "code", records=refused) == ("rev-a", "high")


# --- сбой входа (auth) без успеха: агент не советуется 12 ч (инцидент 14.12) ------------------------


def _auth_fail(agent, ts, model="glm-5.3-flash", task_type="code"):
    return {"kind": "run", "job_id": None, "repo": "proj", "agent": agent, "model": model,
            "effort": None, "task_type": task_type, "status": "failed",
            "reason": "auth", "ts": ts}


def test_auth_failed_without_success_window_and_recovery():
    """Сбой входа (status failed, reason auth) новее последнего успеха агента и свежее
    12 ч — агент исключён; успех после сбоя и возраст снимают исключение; сбой другого
    агента и не-auth сбой не исключают."""
    now = 1_000_000.0
    ok = run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 1, ts=now - 50_000)
    fresh = ok + [_auth_fail("glm-worker", now - 60)]
    assert hw_scores.auth_failed_without_success(fresh, "glm-worker", now)  # внутри окна
    later_ok = run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 1, ts=now - 30)
    assert not hw_scores.auth_failed_without_success(  # успешный прогон после сбоя
        fresh + later_ok, "glm-worker", now)
    # успех СТАРШЕ сбоя: не исключён именно из-за возраста (12 ч истекло); с более новым
    # успехом тест не проверял бы окно вовсе (ревью: vacuous).
    stale = ok + [_auth_fail("glm-worker", now - hw_scores.AUTH_EXCLUSION_S - 1)]
    assert not hw_scores.auth_failed_without_success(stale, "glm-worker", now)  # старше 12 ч
    edge = [_auth_fail("glm-worker", now - hw_scores.AUTH_EXCLUSION_S)]  # без успеха новее — только сам сбой
    assert hw_scores.auth_failed_without_success(edge, "glm-worker", now)  # ровно 12 ч — ещё действует
    assert not hw_scores.auth_failed_without_success(  # сбой чужого агента не при чём
        ok + [_auth_fail("terra-worker", now - 60)], "glm-worker", now)
    non_auth = ok + [{**_auth_fail("glm-worker", now - 60), "reason": "limit"}]
    assert not hw_scores.auth_failed_without_success(non_auth, "glm-worker", now)


def test_pick_agent_skips_auth_failed_agent_and_reports_reason(env):
    """pick_agent_and_effort с записями не советует агента со свежим сбоем входа и
    дописывает причину в skips в том же стиле, что FAIL-03."""
    spec = {"efforts": {"low": "m-low", "high": "m-high"}}
    entries = [
        {"id": "rev-a", "can": ["worker"], "priority": {"worker": 1},
         "hw_run": {"cli": "pi", "models": {"m": dict(spec)}}},
        {"id": "rev-b", "can": ["worker"], "priority": {"worker": 2},
         "hw_run": {"cli": "pi", "models": {"m": dict(spec)}}},
    ]
    now = 1_000_000.0
    skips: list[str] = []
    assert hw_scores.pick_agent_and_effort(
        entries, "m", "code", records=[_auth_fail("rev-a", now - 60)],
        skips=skips, now=now) == ("rev-b", "high")
    assert any("rev-a" in s and "сбой входа (auth)" in s and "явный --agent разрешён" in s
               for s in skips)
    assert not any("rev-b" in s for s in skips)


def test_suggest_skips_agent_with_recent_auth_failure(env):
    """suggest с записями не советует агента со свежим сбоем входа: идёт следующая
    ступень лестницы (мало данных — как прежде, порядок не меняется)."""
    now = 1_000_000.0
    records = [_auth_fail("glm-worker", now - 60), _auth_fail("glm-alt", now - 60)]
    (agent, _model, _effort), _reason = hw_scores.suggest_choice(
        "code", records=records, now=now)
    assert agent == "deepseek-worker"  # оба агента glm-5.3-flash отрезаны — следующая ступень


def test_suggest_names_auth_failure_in_skip_reasons(env):
    """Все ступени лестницы отрезаны сбоем входа — отказ называет причину «сбой входа
    (auth)» среди отсечений (видно и авто-подбору --agent auto, и suggest)."""
    now = 1_000_000.0
    records = [
        _auth_fail("glm-worker", now - 60),
        _auth_fail("glm-alt", now - 60),
        _auth_fail("deepseek-worker", now - 60, model="deepseek-flash"),
        _auth_fail("terra-worker", now - 60, model="gpt-6.1-terra"),
    ]
    with pytest.raises(hw_scores.ScoresError) as exc:
        hw_scores.suggest_choice("code", records=records, now=now, detail={})
    assert "сбой входа (auth)" in str(exc.value)


def test_auth_exclusion_resolves_roster_aliases_both_ways(env):
    """Факт сбоя входа — канонический id агента (hw_run_aliases): кандидат-алиас не
    обходит исключение, запись под устаревшим алиасом исключает канонического агента
    (ревью кругл 2, блокирующая 1: pi → glm-pi, terra → terra-pi)."""
    import yaml

    roster = yaml.safe_load(ROSTER)
    roster["hw_run_aliases"] = {"worker-old": "glm-worker"}
    Path(os.environ["HW_RUN_ROSTER"]).write_text(yaml.safe_dump(roster))
    spec = {"efforts": {"low": "m-low", "high": "m-high"}}
    entries = [
        {"id": "worker-old", "can": ["worker"], "priority": {"worker": 0},
         "hw_run": {"cli": "pi", "models": {"m": dict(spec)}}},
        {"id": "glm-worker", "can": ["worker"], "priority": {"worker": 1},
         "hw_run": {"cli": "pi", "models": {"m": dict(spec)}}},
        {"id": "other-worker", "can": ["worker"], "priority": {"worker": 2},
         "hw_run": {"cli": "pi", "models": {"m": dict(spec)}}},
    ]
    now = 1_000_000.0
    for failed_name in ("glm-worker", "worker-old"):  # запись и под каноническим, и под алиасом
        picked, _effort = hw_scores.pick_agent_and_effort(
            entries, "m", "code", records=[_auth_fail(failed_name, now - 60)], now=now)
        assert picked == "other-worker"  # обе записи одного агента — оба имени отрезаны
    assert hw_scores.auth_agent_names("worker-old") == {"worker-old", "glm-worker"}
    assert hw_scores.auth_agent_names("glm-worker") == {"worker-old", "glm-worker"}
    assert hw_scores.auth_excluded("worker-old", [_auth_fail("glm-worker", now - 60)], now)
    assert not hw_scores.auth_excluded("worker-old", None, now)  # без журнала — не блокируем


@pytest.mark.parametrize("content", [b"\xff", b"- list\n", b"hw_run_aliases: []\n"])
def test_auth_aliases_unreadable_roster_falls_back_to_plain_names(env, content):
    Path(os.environ["HW_RUN_ROSTER"]).write_bytes(content)
    now = 1_000_000.0
    assert hw_scores.auth_excluded("agent", [_auth_fail("agent", now - 60)], now)
    assert hw_scores.auth_agent_names("agent") == {"agent"}


@pytest.mark.parametrize("recovered", [False, True])
@pytest.mark.parametrize("speed,bundle", [(False, False), (True, False), (False, True), (True, True)])
def test_suggestion_auth_uses_raw_records_even_if_job_unreadable(env, monkeypatch, recovered, speed, bundle):
    now = 1_000_000.0
    bad = "job-20261205T100000-aaaaaa"
    failure = {**_auth_fail("glm-worker", now - 60), "job_id": bad if not recovered else None}
    recovery = {**_auth_fail("glm-worker", now - 30), "job_id": bad, "status": "ok", "reason": None}
    records = [failure, _auth_fail("glm-alt", now - 60)] + ([recovery] if recovered else [])
    monkeypatch.setattr(hw_scores, "unreadable_jobs", lambda rows: {bad})
    monkeypatch.setattr(hw_scores.time, "time", lambda: now)
    if bundle:
        agent = hw_scores.suggest_bundle("bugfix", records=records, prefer_speed=speed)["agent"]
    else:
        agent = hw_scores.suggest_choice("code", records=records, prefer_speed=speed, now=now)[0][0]
    assert agent == ("glm-worker" if recovered else "deepseek-worker")


def test_suggest_reads_raw_journal_once_and_skips_broken_lines(env, monkeypatch):
    now = 1_800_000_000.0
    bad = "job-20261205T100000-aaaaaa"
    seed(env, [{**_auth_fail("glm-worker", now - 60), "job_id": bad},
               _auth_fail("glm-alt", now - 60)])
    with scores_file().open("a", encoding="utf-8") as journal:
        journal.write("{broken\nnull\n")
    hw_scores.decision_path(bad).write_text("{broken", encoding="utf-8")
    original = hw_scores.read_records
    calls = []
    def read_once(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(hw_scores, "read_records", read_once)
    assert hw_scores.suggest_choice("code", now=now)[0][0] == "deepseek-worker"
    assert len(calls) == 1


def test_speed_choice_checks_raw_auth_on_actual_speed_candidate(env, monkeypatch):
    now = 1_800_000_000.0
    bad = "job-20261205T100000-aaaaaa"
    records = (run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 5, ts=now - 1000, elapsed=10)
               + [{**v, "ts": now - 1000} for v in verdict_records("glm-worker", "glm-5.3-flash", "high", "code", 5, 0)]
               + [{**_auth_fail("glm-worker", now - 60), "job_id": bad}])
    monkeypatch.setattr(hw_scores, "unreadable_jobs", lambda rows: {bad})
    scoring = hw_scores.load_scoring()
    entries = hw_scores._expand_roster(__import__("yaml").safe_load(ROSTER))["models"]
    baseline = hw_scores.suggest_choice("code", scoring=scoring, entries=entries, records=records[:-1], prefer_speed=True, now=now)
    assert baseline[0][0] == "glm-worker" and "скорость" in baseline[1]
    result = hw_scores.suggest_choice("code", scoring=scoring, entries=entries, records=records, prefer_speed=True, now=now)
    assert result[0][0] != "glm-worker"


def test_premature_ladder_skips_agent_with_recent_auth_failure(env, monkeypatch):
    """Лестница автоповора после premature_finish передаёт журнал в подбор (ревью кругл 2,
    блокирующая 2): агент со свежим сбоем входа не получает повтор — берётся следующая
    ступень лестницы."""
    now = 1_000_000.0
    result = hw_run.resolve_plan("glm-worker", task_mode="implementation")
    result = {**result, "effort": "high"}  # выше high в glm-5.3-flash ступени нет — решает лестница
    monkeypatch.setattr(hw_scores, "read_records", lambda: [_auth_fail("deepseek-worker", now - 60)])
    plan = hw_run._premature_ladder_plan(result, "code", "implementation", now=now)
    assert plan is not None and plan["model_key"] == "gpt-6.1-terra"  # deepseek отрезан — terra


def test_fallback_plan_skips_agent_with_recent_auth_failure(env, monkeypatch):
    """Месячная замена по scoring.fallback проверяет сбой входа (ревью кругл 2, блокирующая 3):
    агент со свежим сбоем пропускается с причиной в limit_skips — заменой становится
    следующий кандидат, а не первый по квоте."""
    import yaml

    import hw_limits
    import limits as live_limits

    roster = yaml.safe_load(ROSTER)
    roster.setdefault("scoring", {})["fallback"] = {"code": ["glm-alt", "deepseek-worker"]}
    Path(os.environ["HW_RUN_ROSTER"]).write_text(yaml.safe_dump(roster))
    monkeypatch.setattr(hw_limits, "active", lambda: {})
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    now = 1_000_000.0
    original = hw_run.resolve_plan("glm-worker", task_mode="implementation")
    monkeypatch.setattr(hw_scores, "read_records", lambda: [_auth_fail("glm-alt", now - 60)])
    plan = hw_run._fallback_plan(original, "code", "implementation", "тест: месячный лимит", now=now)
    assert plan["agent"] == "deepseek-worker"  # glm-alt отрезан сбоем входа — следующий
    assert any("сбой входа (auth)" in line for line in plan.get("limit_skips") or [])


def test_prefer_speed_respects_injected_now_for_auth_exclusion(env):
    """--prefer-speed считает окно сбоя входа по переданному now, а не по системным часам
    (ревью кругл 2, заметка 5): сбой, старый для реального времени, но свежий для now,
    исключает агента из скоростного выбора."""
    fixed = 1_000_000.0  # заметка 5 ревью: фиксированное число, не производная системных часов
    records = (run_records("glm-worker", "glm-5.3-flash", "high", "code", "ok", 5, ts=fixed - 3600)
               + [{**v, "ts": fixed - 3600}
                  for v in verdict_records("glm-worker", "glm-5.3-flash", "high", "code", 5, 0)]
               + [_auth_fail("glm-worker", fixed - 60)])  # для fixed — свежий сбой
    (agent, _model, _effort), _reason = hw_scores.suggest_choice(
        "code", prefer_speed=True, records=records, now=fixed)
    assert agent != "glm-worker"  # исключён по now, не по системным часам


def test_read_small_refuses_oversized_file_without_tail(tmp_path):
    """Сторож снятия #554: большой файл — отказ целиком, хвоста нет (поведение main)."""
    big = tmp_path / "stdout.txt"
    big.write_bytes(b"head" + b"x" * 60)
    with pytest.raises(ValueError, match="not a small regular file"):
        hw_scores._read_small(big, 50)


def test_reconcile_closed_isolates_corrupt_decision_file(env):
    """#754: битый файл решения одного задания не роняет score --reconcile целиком —
    задание остаётся закрытым контекстом группы, остальные кандидаты обрабатываются."""
    bad_id = "job-20261205T100000-aaaaaa"
    ok_id = "job-20261205T100100-bbbbbb"
    bad_path = hw_scores.decision_path(bad_id)
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text("{broken json", encoding="utf-8")
    jobs = [
        {"job_id": bad_id, "mode": "implementation", "branch": "feat/x",
         "head_start": "1111111", "head_end": "2222222", "workdir": "/tmp/w"},
        {"job_id": ok_id, "mode": "implementation", "branch": "feat/y",
         "head_start": "3333333", "head_end": "4444444", "workdir": "/tmp/w"},
    ]
    candidates, skipped, _run_repo, context = hw_scores._reconcile_candidates(jobs, [])
    assert [j["job_id"] for j in candidates] == [ok_id]
    assert [j["job_id"] for j in context] == [bad_id]
    assert skipped["has_verdict"] == 1


def test_stats_accepted_work_filters_unreadable_decision_records(env, monkeypatch, capsys):
    """#754: stats --report --accepted-work передаёт в hw_work_stats.report отфильтрованный
    журнал (calc_records), а не сырой read_records."""
    import hw_work_stats

    bad_id = "job-20261205T100200-cccccc"
    ok_id = "job-20261205T100300-dddddd"
    now = time.time()
    seed(env, [
        {"kind": "verdict", "job_id": bad_id, "verdict": "accept", "source": "pr_merge", "ts": now - 60},
        {"kind": "verdict", "job_id": ok_id, "verdict": "accept", "source": "pr_merge", "ts": now - 30},
    ])
    bad_path = hw_scores.decision_path(bad_id)
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text("{corrupt", encoding="utf-8")

    seen_records = []
    orig_report = hw_work_stats.report

    def spy_report(*args, **kwargs):
        seen_records.extend(kwargs.get("records") or ())
        return orig_report(*args, **kwargs)

    monkeypatch.setattr(hw_work_stats, "report", spy_report)
    hw_scores.cmd_report(days=7, as_json=True, accepted_work=True, now=now)
    capsys.readouterr()
    assert [r.get("job_id") for r in seen_records] == [ok_id]


def test_fifo_decision_path_is_treated_as_unreadable_not_missing(env):
    """#754: FIFO на месте файла решения не считается отсутствующим файлом —
    unreadable_jobs, effective_verdict и _reconcile_closed изолируют такое задание."""
    fifo_id = "job-20261205T100400-eeeeee"
    ok_id = "job-20261205T100500-ffffff"
    fifo_path = hw_scores.decision_path(fifo_id)
    fifo_path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(fifo_path)
    records = [
        {"kind": "verdict", "job_id": fifo_id, "verdict": "accept", "source": "pr_merge", "ts": time.time()},
        {"kind": "verdict", "job_id": ok_id, "verdict": "accept", "source": "pr_merge", "ts": time.time()},
    ]
    filtered, bad = hw_scores.calc_records(records)
    assert bad == {fifo_id}
    assert [r["job_id"] for r in filtered] == [ok_id]
    with pytest.raises(hw_scores.ScoresError):
        hw_scores.effective_verdict(fifo_id, records)
    assert hw_scores._reconcile_closed(fifo_id, records) is True
