"""Frozen, prompt-free evidence: normalized native turns and a fixed intake cohort."""
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_work_stats as stats

START = 1_799_000_000
END = START + 86_400
FOLLOW = END + 3_600
SHA0, SHA1, SHA2 = (ch * 40 for ch in "abc")


def pi_events(*messages):
    events = []
    for message in messages:
        events.extend([{"type": "turn_start"}, {"type": "message_end", "message": message},
                       {"type": "turn_end", "message": message}])
    return [*events, {"type": "agent_end", "messages": list(messages)}]


def pi_message(api="openai-completions", **usage):
    values = {"input": 20, "cacheRead": 6, "cacheWrite": 3, "output": 10,
              "reasoning": 4, "totalTokens": 39} | usage
    return {"role": "assistant", "api": api, "stopReason": "stop", "usage": values}


def oc_events(cli):
    def step(kind, pk, **data):
        return {"type": kind.replace("-", "_"), "sessionID": "ses_123", "part": {
            "type": kind, "id": pk, "sessionID": "ses_123", "messageID": "msg_12", **data}}

    tokens = {"input": 20, "output": 6, "reasoning": 4, "cache": {"read": 6, "write": 3}}
    v1 = cli == "opencode"
    if v1:
        tokens["total"] = 39
    start = step("step-start", "prt_01")
    first = step("step-finish", "prt_02", reason="tool-calls", tokens=tokens)
    last = step("step-finish", "prt_04", reason="stop", tokens=tokens)
    return [start, first, *([step("step-start", "prt_03")] if v1 else []), last, last,
            {"type": "session.usage.updated", "tokens": {"input": 9999}}]


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def trace(folder, cli, events):
    if cli == "pi":
        argv = [f"/bin/{cli}", "--mode", "rpc"]
    elif cli == "codex":
        argv = ["codex", "exec", "--json", "prompt"]
    elif cli == "agy":
        argv = ["agy", "--output-format", "json", "--print", "prompt"]
    else:
        argv = [cli, "run", "--format", "json"]
    write_json(folder / "command.json", {"argv": argv})
    (folder / "stdout.txt").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")


def job(root, ts, task=None, *, status="ok", mode="implementation", repo="repo", link=None,
        cli="pi", events=(), head=SHA1, elapsed=20, suffix="abcdef"):
    folder = root / ("job-" + datetime.fromtimestamp(ts, timezone.utc).astimezone().strftime("%Y%m%dT%H%M%S") + "-" + suffix)
    folder.mkdir()
    common = {"task_id": task, "repo": repo, "workdir": str(root), "agent": "sample"}
    write_json(folder / "request.json", common | {"task_mode": mode, "reviewed_job_id": link})
    if status is not None:
        write_json(folder / "result.json", common | {
            "job_id": folder.name, "status": status, "mode": mode, "answer": "abcdabcd",
            "started_at": ts, "elapsed_s": elapsed, "head_start": head if mode == "review" else SHA0, "head_end": head,
            "branch": "feat/topic", "rc": 0 if status == "ok" else 1})
        write_json(folder / "status.json", {"state": "done" if status == "ok" else "failed",
                                            "finished_at": ts + elapsed, "started_at": ts})
    if events:
        trace(folder, cli, events)
    return folder


def report(root, records=(), prs=None):
    return stats.report(root, start=START, until=END, follow_up=FOLLOW, repo="repo",
                        records=records, pr_observations=prs)


def test_cohort_uses_review_link_and_includes_retry_failure_and_follow_up(tmp_path):
    failed = job(tmp_path, START + 10, "task-1", status="failed", events=pi_events(pi_message()))
    attempt = failed / "attempt-1"
    attempt.mkdir()
    result = json.loads((failed / "result.json").read_text())
    write_json(attempt / "result.json", result | {"started_at": START + 10})
    write_json(failed / "result.json", result | {"started_at": START + 20, "prior_starts": [["sample", START + 10]]})
    write_json(failed / "status.json", {"state": "failed", "started_at": START + 20, "finished_at": START + 40})
    trace(attempt, "pi", pi_events(pi_message(api="anthropic-messages", reasoning=None)))
    fixed = job(tmp_path, END + 100, "task-1", head=SHA2, events=pi_events(pi_message()))
    job(tmp_path, START + 100, mode="review", link=failed.name, events=pi_events(pi_message()))
    job(tmp_path, END + 101, "too-late")
    job(tmp_path, START + 101, "open", status=None)
    old = job(tmp_path, START - 1, "old")
    job(tmp_path, START + 102, "old")
    adhoc = job(tmp_path, START + 103, mode="review", cli="codex", events=[{"tokens": {"output": 900}}])
    records = [{"kind": "verdict", "job_id": fixed.name, "repo": "repo", "verdict": "accept",
                "source": "pr_merge", "ts": END + 135},
               {"kind": "run", "job_id": old.name, "status": "ok", "ts": START + 20},
               {"kind": "verdict", "job_id": adhoc.name, "verdict": "accept", "source": "review",
                "ts": START + 140}]
    result = report(tmp_path, records)
    assert result["started"] == 2
    assert result["accepted"] is None
    assert result["acceptance_unavailable_reason"] == "no_task_acceptance_source"
    assert result["verified_merges"]["merged_tasks"] == 0  # SHA-less score is not exact merge evidence
    assert report(tmp_path, [records[0] | {"sha": SHA1}])["verified_merges"]["merged_tasks"] == 0
    exact = report(tmp_path, [records[0] | {"sha": SHA2}, *records[1:]])
    assert exact["verified_merges"]["merged_tasks"] == 1
    assert exact["verified_merges"]["observed_tokens_per_verified_merge"] == 156
    assert exact["verified_merges"]["usage_per_verified_merge"] == 156  # failed but fully measured
    assert exact["verified_merges"]["usage"]["failed_attempts"] == 2
    assert exact["verified_merges"]["time_to_merge_samples"] == 0  # score write time is not merge time
    assert result["outside_cohort"]["jobs"] == 2
    item = next(task for task in result["tasks"] if task["task_id"] == "task-1")
    assert item["acceptance"] is item["time_to_acceptance_s"] is item["verified_merge"] is None
    assert next(t for t in exact["tasks"] if t["task_id"] == "task-1")["verified_merge"]["source"] == "pr_merge_observed"
    assert item["usage"]["attempts"] == 4
    assert item["usage"]["measured"] == {"input": 80, "cache_read": 24, "cache_write": 12,
                                         "output": 40, "reasoning_in_output": 12, "total": 156}
    assert item["usage"]["reasoning_attempts"] == 3
    assert result["unassigned"]["jobs"] == 1
    assert result["unassigned"]["measured"]["total"] is None
    assert result["unassigned"]["estimated_output"] == 2
    assert result["cohort_usage"]["measured"]["total"] == 156  # available without acceptance or a verified merge
    assert result["observed_tokens_per_accepted_task"] is result["usage_per_accepted_task"] is None


def test_exact_merge_time_not_branch_or_review_status(tmp_path):
    landed = job(tmp_path, START + 10, "exact", events=pi_events(pi_message()))
    same_branch = job(tmp_path, START + 11, "not-landed", head=SHA2, events=pi_events(pi_message()))
    (same_branch / "acceptance.json").write_text("{}")
    (same_branch / "accepted.json").write_text("{}")
    base_pr = {"number": 5, "headRefName": "feat/topic", "baseRefName": "main", "state": "MERGED",
               "mergedAt": datetime.fromtimestamp(START + 100, timezone.utc).isoformat(),
               "headRefOid": SHA1}
    records = [{"kind": "verdict", "job_id": same_branch.name, "verdict": "accept", "source": "review",
                "ts": START + 90}]
    for bad_pr in (base_pr | {"baseRefName": "staging"}, base_pr | {"mergedAt": "2029-01-01T00:00:00Z"},
                   base_pr | {"headRefOid": SHA1[:8]},
                   base_pr | {"headRefOid": "f" * 40, "commits": [{"oid": SHA1}]}, base_pr | {"state": "OPEN"}):
        assert report(tmp_path, records, {str(tmp_path): ("origin", [bad_pr])})["verified_merges"]["merged_tasks"] == 0
    records.append({"kind": "verdict", "job_id": landed.name, "repo": "repo", "verdict": "accept",
                    "source": "pr_merge", "sha": SHA1, "ts": START + 85})
    result = report(tmp_path, records, {str(tmp_path): ("origin", [base_pr])})
    merge = result["verified_merges"]
    assert result["accepted"] is result["median_time_to_acceptance_s"] is None
    assert merge["merged_tasks"] == 1
    assert merge["median_time_to_merge_s"] == 90  # direct exact PR date wins over local observed time
    assert result["tasks"][0]["verified_merge"]["job_id"] == landed.name
    assert merge["usage_per_verified_merge"] == 39


def test_review_only_task_has_usage_but_no_acceptance_from_review_or_archive(tmp_path):
    reviewer = job(tmp_path, START + 10, "review-only", mode="review", events=pi_events(pi_message()))
    write_json(reviewer / "acceptance.json", {"verdict": "accept"})
    write_json(reviewer / "accepted.json", {"status": "archived"})
    verdict = {"kind": "verdict", "job_id": reviewer.name, "repo": "repo", "verdict": "accept",
               "source": "review", "sha": SHA1, "ts": START + 90}
    result = report(tmp_path, [verdict])
    assert result["started"] == 1
    assert result["accepted"] is result["median_time_to_acceptance_s"] is None
    assert result["verified_merges"]["merged_tasks"] == 0
    task = result["tasks"][0]
    assert task["task_id"] == "review-only"
    assert task["usage"]["measured"]["total"] == 39
    assert task["acceptance"] is task["time_to_acceptance_s"] is None


@pytest.mark.parametrize("cli", ["opencode", "opencode2"])
def test_opencodes_use_per_step_part_usage_once_not_session_totals(tmp_path, cli):
    folder = job(tmp_path, START + 10, "task", cli=cli, events=oc_events(cli))
    result = report(tmp_path)["tasks"][0]["usage"]
    assert result["measured"] == {"input": 40, "cache_read": 12, "cache_write": 6,
                                  "output": 20, "reasoning_in_output": 8, "total": 78}
    assert result["complete_attempts"] == 1
    argv = json.loads((folder / "command.json").read_text())["argv"]
    assert stats.scores.collect_run_usage(folder, argv) == (
        (None, False), {"version": 1, "totals": result["measured"], "partial": False})
    (folder / "stdout.txt").unlink()
    assert report(tmp_path)["tasks"][0]["usage"]["unknown_attempts"] == 1


def test_duplicate_pi_turn_end_without_start_cannot_add_another_response(tmp_path):
    native = pi_message() | {"responseId": "resp-one"}
    events = pi_events(native)
    events.insert(-1, events[-2])
    events.insert(-1, {"type": "turn_end", "message": native | {"responseId": "resp-unexpected"}})
    job(tmp_path, START + 10, "task", events=events)
    usage = report(tmp_path)["tasks"][0]["usage"]
    assert usage["measured"]["total"] == 39 and usage["partial_attempts"] == 1


def test_corrupt_malformed_overlapping_and_truncated_usage_stays_partial(tmp_path):
    invalid = [pi_message(input=True), pi_message(input=1.5), pi_message(output=-1),
               pi_message(output=3, totalTokens=32), pi_message(totalTokens=58), pi_message(cacheRead=None),
               pi_message(api="unverified-api")]
    folder = job(tmp_path, START + 15, "task", events=pi_events(pi_message(), *invalid))
    with (folder / "stdout.txt").open("a") as out:
        out.write('{"type":"turn_start"}\n{"type":')
    usage = report(tmp_path)["tasks"][0]["usage"]
    assert usage["partial_attempts"] == 1
    assert usage["measured"]["total"] == 39
    assert usage["estimated_output"] is None


def test_link_conflict_bad_receipt_or_future_completion_does_not_count(tmp_path):
    original = job(tmp_path, START + 10, "task", elapsed=FOLLOW - START + 1, events=pi_events(pi_message()))
    review = job(tmp_path, START + 30, "other-task", mode="review", link=original.name)
    (review / "stdout.txt").symlink_to(original / "stdout.txt")
    (review / "command.json").symlink_to(original / "command.json")
    bad = job(tmp_path, START + 31, "malformed")
    (bad / "request.json").write_text('[{}]')
    records = [{"kind": "verdict", "job_id": original.name, "repo": "repo", "source": "pr_merge",
                "verdict": "accept", "ts": FOLLOW + 1}]
    result = report(tmp_path, records)
    assert result["accepted"] is None
    assert result["verified_merges"]["merged_tasks"] == 0
    assert result["tasks"][0]["usage"]["measured"]["total"] is None
    assert result["unassigned"]["jobs"] == 2
    assert result["coverage"]["conflicting_review_links"] == 1
    assert result["observed_tokens_per_accepted_task"] is None


@pytest.mark.parametrize("change", ["matching", "missing", "unknown_task", "contradictory_task", "wrong_head"])
def test_review_link_overrides_no_unverified_task_claim(tmp_path, change):
    target = job(tmp_path, START + 10, None if change == "unknown_task" else "task")
    reviewer = job(tmp_path, START + 40, "task", mode="review",
                   link=target.name if change != "missing" else "job-20270121T010000-aaa000",
                   head=SHA2 if change == "wrong_head" else SHA1, events=pi_events(pi_message()))
    if change == "contradictory_task":
        path = target / "result.json"
        write_json(path, json.loads(path.read_text()) | {"task_id": "another-task"})
    section = report(tmp_path)
    attributed = any(reviewer.name in item["job_ids"] for item in section["tasks"])
    assert attributed == (change == "matching")
    assert section["unassigned"]["jobs"] == {"matching": 0, "unknown_task": 2, "contradictory_task": 2}.get(change, 1)


@pytest.mark.parametrize("other_task", ["task", "different", None])
def test_exact_review_sidecar_requires_unanimous_verified_targets(tmp_path, other_task):
    target = job(tmp_path, START + 10, "task")
    other = job(tmp_path, START + 11, other_task)
    reviewer = job(tmp_path, START + 40, mode="review", events=pi_events(pi_message()))
    for name in ("request.json", "result.json"):
        path = reviewer / name
        write_json(path, json.loads(path.read_text()) | {"review_admission": {"author_families": ["glm"]}})
    write_json(reviewer / "review_authors.json", {"job_id": reviewer.name, "sha": SHA1,
                                                 "author_jobs": [target.name, other.name]})
    section = report(tmp_path)
    attributed = any(reviewer.name in item["job_ids"] for item in section["tasks"])
    assert attributed == (other_task == "task")


def test_repo_filter_precedes_first_job_selection(tmp_path):
    job(tmp_path, START - 1, "task", repo="other")
    local = job(tmp_path, START + 1, "task")
    section = report(tmp_path)
    assert section["started"] == 1
    assert section["tasks"][0]["job_ids"] == [local.name]


def test_unavailable_jobs_root_is_visible_in_markdown(tmp_path):
    root = tmp_path / "link"
    root.symlink_to(tmp_path, target_is_directory=True)
    section = report(root)
    assert not section["coverage"]["jobs_root_available"]
    assert "Каталог заданий недоступен" in stats.render(section)


def test_root_result_is_charged_once_against_metadata_budget(tmp_path, monkeypatch):
    folder = job(tmp_path, START + 10, "task", events=pi_events(pi_message()))
    limit = sum((folder / name).stat().st_size for name in
                ("request.json", "result.json", "status.json", "command.json"))
    monkeypatch.setattr(stats, "META_BUDGET", limit)
    section = report(tmp_path)
    assert not section["coverage"]["metadata_budget_exhausted"]
    assert section["tasks"][0]["usage"]["measured"]["total"] == 39


def test_non_regular_files_and_read_budget_are_exposed(tmp_path, monkeypatch):
    folder = job(tmp_path, START + 10, "task", events=pi_events(pi_message()))
    (folder / "stdout.txt").unlink()
    os.mkfifo(folder / "stdout.txt")
    result = report(tmp_path)
    assert result["tasks"][0]["usage"]["unknown_attempts"] == 1
    monkeypatch.setattr(stats, "META_BUDGET", 1)
    result = report(tmp_path)
    assert result["coverage"]["metadata_budget_exhausted"]
    assert result["started"] == 0


def test_new_attempts_do_not_fall_back_to_stdout_and_missing_retry_is_unknown(tmp_path, monkeypatch):
    folder = job(tmp_path, START + 10, "task", events=pi_events(pi_message()))
    (folder / "attempt-1").mkdir()  # archive directory survived, receipt did not
    receipt_path = folder / "result.json"
    result = json.loads(receipt_path.read_text())
    totals = {"input": 20, "cache_read": 6, "cache_write": 3, "output": 10,
              "reasoning_in_output": 4, "total": 39}
    capture = {"version": 1, "partial": False, "totals": totals}
    monkeypatch.setattr(stats, "LOG_BUDGET", 0)
    for captured, known in [(capture, True), (capture | {"totals": totals | {"input": 21}}, False),
                            (capture | {"version": 2}, False), (None, False)]:
        write_json(receipt_path, result | {"native_usage": captured, "prior_starts": [["sample", START + 1]]})
        data = report(tmp_path)
        usage = data["tasks"][0]["usage"]
        assert usage["attempts"] == 2
        assert usage["unknown_attempts"] == (1 if known else 2)
        assert usage["measured"]["total"] == (39 if known else None)
        assert not data["coverage"]["stdout_budget_exhausted"]
    write_json(receipt_path, result)  # legacy fallback is still bounded and reports the gap
    assert report(tmp_path)["coverage"]["stdout_budget_exhausted"]


def test_one_pass_keeps_legacy_values_but_excludes_ambiguous_native_json(tmp_path):
    folder = job(tmp_path, START + 10, "task", events=pi_events(pi_message(), pi_message()))
    stdout = folder / "stdout.txt"
    original = stdout.read_text()
    stdout.write_text(original.replace('"input": 20', '"input": 99, "input": 20', 2))
    argv = json.loads((folder / "command.json").read_text())["argv"]
    legacy, capture = stats.scores.collect_run_usage(folder, argv)
    # Legacy ignores duplicate input keys; native drops the ambiguous turn, not the valid one.
    assert legacy == stats.scores.stdout_output_tokens(folder) == (28, True)
    assert capture["partial"] and capture["totals"]["total"] == 39


def test_cached_partial_retry_preserves_observed_usage_without_double_counting(tmp_path):
    folder = job(tmp_path, START + 10, "task", status="failed")
    attempt = folder / "attempt-1"
    attempt.mkdir()
    result = json.loads((folder / "result.json").read_text())
    capture = {"version": 1, "partial": True,
               "totals": {"input": 20, "cache_read": 6, "cache_write": 3, "output": 10, "total": 39}}
    write_json(attempt / "result.json", result | {"native_usage": capture})
    # Cancellation can republish an archived result at the root.
    write_json(folder / "result.json", result | {"native_usage": capture,
                                               "prior_starts": [["sample", START + 10]]})
    for pruned in (False, True):
        if pruned:
            (attempt / "result.json").unlink()
            attempt.rmdir()
        usage = report(tmp_path)["cohort_usage"]
        assert (usage["attempts"], usage["partial_attempts"], usage["measured"]["total"]) == (1, 1, 39)


# --- нативный расход codex и agy ------------------------------------------------------------------


def _usage(folder):
    argv = json.loads((folder / "command.json").read_text())["argv"]
    return stats.scores.collect_run_usage(folder, argv)[1]


def test_codex_turn_completed_usage_is_input_without_cache(tmp_path):
    """Живой stdout задания sol-codex 26.12: input_tokens ВКЛЮЧАЕТ cached_input_tokens,
    reasoning — часть output; hw-run считает input без кеша и тот же total."""
    events = [
        {"type": "thread.started", "thread_id": "01a2b311-4a1a-7fb1-8f6d-4f58501fa181"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
        {"type": "turn.completed", "usage": {"input_tokens": 5212738, "cached_input_tokens": 5083833,
                                            "cache_write_input_tokens": 0, "output_tokens": 37106,
                                            "reasoning_output_tokens": 17178}},
    ]
    folder = job(tmp_path, START + 10, "task", cli="codex", events=events)
    assert _usage(folder) == {"version": 1, "totals": {"input": 128905, "cache_read": 5083833,
                                                       "cache_write": 0, "output": 37106,
                                                       "reasoning_in_output": 17178,
                                                       "total": 5249844},
                              "partial": False}
    assert report(tmp_path)["tasks"][0]["usage"]["complete_attempts"] == 1


@pytest.mark.parametrize("separators", [(",", ":"), (", ", ": ")])
@pytest.mark.parametrize("kind, measured", [("item.completed", True), ("turn.completed", False)])
def test_codex_long_item_line_does_not_stop_native_usage(tmp_path, kind, measured, separators):
    """Вывод инструмента длиннее 1 МиБ расхода не несёт; длинная строка другого вида — неизвестность."""
    turn = {"type": "turn.completed", "usage": {"input_tokens": 30, "cached_input_tokens": 10,
                                                "output_tokens": 6}}
    folder = job(tmp_path, START + 10, "task", cli="codex", events=[turn])
    lines = [{"type": kind, "item": {"text": "x" * (2 * 1024 * 1024 + 5)}}, turn]
    (folder / "stdout.txt").write_text(
        "".join(json.dumps(line, separators=separators) + "\n" for line in lines))
    native = _usage(folder)
    with open(folder / "stdout.txt", "rb") as handle:
        totals, partial = stats.NativeTurns("codex").read(handle, (folder / "stdout.txt").stat().st_size)
    if measured:
        assert native["totals"]["total"] == totals["total"] == 36
        assert native["partial"] is partial is False
    else:
        assert native is None and not totals and partial is True


def test_codex_completed_turns_are_summed_and_a_failed_turn_stays_partial(tmp_path):
    events = [{"type": "turn.completed", "usage": {"input_tokens": 30, "cached_input_tokens": 10,
                                                   "output_tokens": 6, "reasoning_output_tokens": 2}},
              {"type": "turn.completed", "usage": {"input_tokens": 50, "cached_input_tokens": 20,
                                                   "output_tokens": 9, "reasoning_output_tokens": 3}}]
    folder = job(tmp_path, START + 10, "task", cli="codex", events=events)
    assert _usage(folder)["totals"] == {"input": 50, "cache_read": 30, "cache_write": 0,
                                        "output": 15, "reasoning_in_output": 5, "total": 95}
    events = [{"type": "turn.failed"},
              {"type": "turn.completed", "usage": {"input_tokens": 30, "cached_input_tokens": 10,
                                                   "output_tokens": 6}}]
    folder = job(tmp_path, START + 20, "task", cli="codex", events=events, suffix="bbbbbb")
    native = _usage(folder)
    # провал хода помечает попытку неполной, расход завершившегося хода остаётся при ней
    assert native["partial"] is True and native["totals"]["total"] == 36


def test_codex_usage_components_that_do_not_add_up_give_no_number(tmp_path):
    bad = ({"input_tokens": 5, "cached_input_tokens": 10, "output_tokens": 6},  # кеш больше входа
           {"input_tokens": 5, "output_tokens": 1, "reasoning_output_tokens": 9},  # reasoning > output
           {"input_tokens": 0, "output_tokens": 0},  # нулевой счётчик — не расход
           {"input_tokens": "5", "output_tokens": 1})  # не целые числа
    for n, usage in enumerate(bad):
        folder = job(tmp_path, START + 10, "task", cli="codex",
                     events=[{"type": "turn.completed", "usage": usage}], suffix=f"bad0{n}")
        assert _usage(folder) is None


def test_codex_declared_total_tokens_mismatch_gives_no_number(tmp_path):
    """total_tokens, если назван, сверяется с input_tokens + output_tokens (как declared_total
    у Pi): расхождение — негодный счётчик, числа нет; совпало или поля нет — прежний путь."""
    good = {"input_tokens": 30, "cached_input_tokens": 10, "output_tokens": 6, "total_tokens": 36}
    folder = job(tmp_path, START + 10, "task", cli="codex", events=[{"type": "turn.completed", "usage": good}])
    assert _usage(folder)["totals"]["total"] == 36
    bad = good | {"total_tokens": 40}
    folder = job(tmp_path, START + 20, "task", cli="codex",
                 events=[{"type": "turn.completed", "usage": bad}], suffix="bad001")
    assert _usage(folder) is None


def test_agy_final_envelope_usage_counts_thinking_inside_output(tmp_path):
    """Живой итог agy 26.12: input без кеша, output включает thinking, cache_read отдельным
    полем; неуспешный конверт — расход неполный, а не «полный»."""
    envelope = {"conversation_id": "8b9e8da4-9b6b-4366-bf9a-6e9ea88d1cc5", "status": "SUCCESS",
                "response": "done", "usage": {"input_tokens": 266508, "output_tokens": 74052,
                                              "thinking_tokens": 45825, "cache_read_tokens": 7655750,
                                              "total_tokens": 340560}}
    folder = job(tmp_path, START + 10, "task", cli="agy", events=[envelope])
    assert _usage(folder) == {"version": 1, "totals": {"input": 266508, "cache_read": 7655750,
                                                       "cache_write": 0, "output": 74052,
                                                       "reasoning_in_output": 45825,
                                                       "total": 7996310},
                              "partial": False}
    folder = job(tmp_path, START + 20, "task", cli="agy", events=[envelope | {"status": "ERROR"}],
                 suffix="bbbbbb")
    native = _usage(folder)
    assert native["partial"] is True and native["totals"]["total"] == 7996310
    folder = job(tmp_path, START + 30, "task", cli="agy",
                 events=[envelope | {"usage": {"input_tokens": 5, "output_tokens": 1,
                                               "thinking_tokens": 9}}], suffix="cccccc")
    assert _usage(folder) is None  # thinking > output: счётчики не бьются — числа нет


def test_codex_and_agy_native_cli_recognition():
    assert stats.native_cli(["codex", "exec", "-m", "m", "--json", "p"]) == "codex"
    assert stats.native_cli(["codex", "exec", "p"]) is None  # без --json нет JSONL-событий
    assert stats.native_cli(["agy", "--output-format", "json", "--print", "p"]) == "agy"
    assert stats.native_cli(["agy", "--print", "p"]) is None


def test_captured_usage_accepts_receipts_with_and_without_child_sessions(tmp_path):
    """Квитанции с необязательным child_sessions (потомки Codex) и старые без него читаются
    одинаково; чужое значение поля квитанцию бракует как раньше."""
    root = {"version": 1, "partial": False,
            "totals": {"input": 20, "cache_read": 6, "cache_write": 3, "output": 10,
                       "reasoning_in_output": 4, "total": 39}}
    with_child = {**root, "child_sessions": 2}
    assert stats._captured_usage(root) == (root["totals"], False)
    assert stats._captured_usage(with_child) == (root["totals"], False)
    assert stats._captured_usage({**root, "child_sessions": -1}) == ({}, True)
    assert stats._captured_usage({**root, "child_sessions": "2"}) == ({}, True)
    folder = job(tmp_path, START + 10, "task", status="failed")
    write_json(folder / "result.json", json.loads((folder / "result.json").read_text())
               | {"native_usage": with_child})
    usage = report(tmp_path)["cohort_usage"]
    assert (usage["attempts"], usage["partial_attempts"], usage["measured"]["total"]) == (1, 0, 39)
