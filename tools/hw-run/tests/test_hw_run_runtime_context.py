"""Тесты рантайм-блока бюджета времени и канала ENV_PROBLEM в hw_run."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hw_run


def test_runtime_context_block_formats_timeouts_and_env_problem():
    both = hw_run._runtime_context_block(300.0, 1800.0)
    assert "hard timeout 300s" in both
    assert "stall timeout 1800s" in both
    assert "ENV_PROBLEM:" in both

    stall_only = hw_run._runtime_context_block(None, 1800.0)
    assert "no hard timeout" in stall_only
    assert "stall timeout 1800s" in stall_only
    assert "ENV_PROBLEM:" in stall_only

    hard_only = hw_run._runtime_context_block(120.0, None)
    assert "hard timeout 120s" in hard_only
    assert "stall timeout" not in hard_only

    zero = hw_run._runtime_context_block(0, 1800.0)
    assert "hard timeout 0s" in zero
    assert "no hard timeout" not in zero

    frac = hw_run._runtime_context_block(0.25, 1800.0)
    assert "hard timeout 0.25s" in frac

    no_stall = hw_run._runtime_context_block(None, 0)
    assert "stall timeout" not in no_stall


def test_extract_env_problems_parses_outside_fences_redacts_and_deduplicates():
    fake_tok = "gh" + "p_" + "1" * 20
    answer = (
        "Готово.\n"
        "```text\n"
        "ENV_PROBLEM: inside code fence must be ignored\n"
        "```\n"
        "> ```text\n"
        "> ENV_PROBLEM: inside unclosed quote fence must be ignored\n"
        "ENV_PROBLEM: real issue after quote exit\n"
        "- ```text\n"
        "  ENV_PROBLEM: inside list code fence must be ignored\n"
        "  ```\n"
        "- **ENV_PROBLEM**: claude binary missing in sandbox\n"
        f"ENV_PROBLEM: proxy failed with token={fake_tok} and Bearer {fake_tok}\n"
        "ENV_PROBLEM: claude binary missing in sandbox\n"
        'PASSWORD="line1\\\nENV_PROBLEM: secret_tail_must_not_leak"\n'
    )
    problems = hw_run.extract_env_problems(answer)
    assert len(problems) == 3
    assert problems[0] == "real issue after quote exit"
    assert problems[1] == "claude binary missing in sandbox"
    assert fake_tok not in problems[2]
    assert "proxy failed" in problems[2]
    assert all("secret_tail_must_not_leak" not in p for p in problems)


def test_write_result_records_env_problems_in_result_and_journal(tmp_path, monkeypatch):
    jobs_dir = tmp_path / "jobs"
    job = jobs_dir / "job-test-env-1"
    job.mkdir(parents=True)
    monkeypatch.setattr(hw_run, "jobs_root", lambda: jobs_dir)

    res = hw_run.write_result(
        job,
        {
            "job_id": "job-test-env-1",
            "task_id": "t-1",
            "agent": "sol-pi",
            "repo": "hollywool-agents",
            "answer": "Done.\nENV_PROBLEM: bun missing in PATH\n",
        },
    )
    assert res["env_problems"] == ["bun missing in PATH"]
    saved = json.loads((job / "result.json").read_text(encoding="utf-8"))
    assert saved["env_problems"] == ["bun missing in PATH"]

    journal = tmp_path / "env_problems.jsonl"
    assert journal.is_file()
    lines = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["job_id"] == "job-test-env-1"
    assert lines[0]["problems"] == ["bun missing in PATH"]


def test_write_result_omits_env_problems_when_none(tmp_path, monkeypatch):
    jobs_dir = tmp_path / "jobs"
    job = jobs_dir / "job-test-env-2"
    job.mkdir(parents=True)
    monkeypatch.setattr(hw_run, "jobs_root", lambda: jobs_dir)

    res = hw_run.write_result(job, {"job_id": "job-test-env-2", "answer": "All green."})
    assert "env_problems" not in res
    assert not (tmp_path / "env_problems.jsonl").exists()


def test_write_result_is_fail_open_when_journal_is_locked_or_symlink(tmp_path, monkeypatch):
    import fcntl

    jobs_dir = tmp_path / "jobs"
    job = jobs_dir / "job-test-env-3"
    job.mkdir(parents=True)
    monkeypatch.setattr(hw_run, "jobs_root", lambda: jobs_dir)
    monkeypatch.setattr(hw_run, "_ENV_JOURNAL_LOCK_WAIT_S", 0.05)

    journal = tmp_path / "env_problems.jsonl"
    journal.write_text("", encoding="utf-8")
    with open(journal, "r+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            res = hw_run.write_result(
                job, {"job_id": "job-test-env-3", "answer": "ENV_PROBLEM: locked journal test"}
            )
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    assert res["env_problems"] == ["locked journal test"]
    assert json.loads((job / "result.json").read_text(encoding="utf-8"))["env_problems"] == [
        "locked journal test"
    ]
    assert journal.read_text(encoding="utf-8") == ""

    # Symlink journal must never be followed
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched\n", encoding="utf-8")
    journal.unlink()
    journal.symlink_to(outside)
    hw_run.write_result(job, {"job_id": "job-test-env-3", "answer": "ENV_PROBLEM: symlink test"})
    assert outside.read_text(encoding="utf-8") == "untouched\n"

    # FIFO without reader must fail-open immediately (O_NONBLOCK) without hanging
    import os
    journal.unlink()
    os.mkfifo(journal)
    res_fifo = hw_run.write_result(job, {"job_id": "job-test-env-3", "answer": "ENV_PROBLEM: fifo test"})
    assert res_fifo["env_problems"] == ["fifo test"]
