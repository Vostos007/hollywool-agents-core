"""The night loop proposes fixes. Only subsequent receipts can show an effect."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_events
import hw_feedback as feedback

SIG = "a" * 12
BEFORE, FIX, AFTER = ("b" * 40, "c" * 40, "d" * 40)


def test_closed_pair_has_one_successor_and_no_inferred_deployment():
    records = [
        {
            "accepted": True,
            "sig": SIG,
            "reason": f"PR создан: https://github.com/Vostos007/hollywool-agents/pull/{n}",
        }
        for n in (602, 555, 602)
    ]
    prs = {602: ("CLOSED", None), 555: ("CLOSED", None), 613: ("MERGED", FIX)}
    lines = feedback.outcomes(records, prs, [], [AFTER, FIX, BEFORE])
    assert len(lines) == 1 and "#555,#602" in lines[0] and "#613" in lines[0]
    assert "pending" in lines[0]
    assert not feedback.outcomes(
        [{"accepted": False, "sig": SIG, "reason": records[0]["reason"]}], prs, [], []
    )


def test_comparison_requires_matching_release_and_workload():
    def event(release, job, sig, model="m"):
        return {
            "release_sha": release,
            "job_id": job,
            "sig": sig,
            "model": model,
            "agent": "a",
            "work_kind": "check",
        }

    events = [event(BEFORE, "1", SIG), event(AFTER, "2", "e" * 12), event(AFTER, "3", SIG, "other")]
    assert "pending" in feedback.effect(SIG, FIX, events, [AFTER, FIX])
    assert "pending" in feedback.effect(SIG, FIX, events, [AFTER, BEFORE])
    summary = feedback.effect(SIG, FIX, events + events, [AFTER, FIX, BEFORE])
    assert "1/1" in summary and "0/1" in summary and "sparse" in summary


def test_pr_facts_are_not_verdicts():
    rows = [
        {
            "kind": "run",
            "repo": "hollywool-agents",
            "task_mode": "implementation",
            "job_id": str(i),
            "status": "ok",
            "ts": 100,
            "task_id": "a",
        }
        for i in range(4)
    ]
    rows += [
        {"kind": "verdict", "job_id": str(i), "source": "pr_sequence", "verdict": "return", "ts": 101}
        for i in range(4)
    ]
    assert "returns=0" in feedback.coverage(rows, 110)[0]
    rows.extend(dict(r, source="review") for r in rows[4:8])
    assert "returns=4" in feedback.coverage(rows, 110)[0]
    assert "tokens unknown=4" in feedback.coverage(rows, 110)[0]


def test_release_marker(tmp_path):
    p = tmp_path / "RELEASE_SHA"
    assert hw_events.release_sha(p) is None
    p.write_text("invalid")
    assert hw_events.release_sha(p) is None
    p.write_text(AFTER + "\n")
    assert hw_events.release_sha(p) == AFTER


def test_task_rollup_includes_review_and_keeps_unknowns():
    rows = [
        {
            "kind": "run",
            "repo": "hollywool-agents",
            "task_id": "a",
            "task_mode": mode,
            "ts": 99,
            "job_id": mode,
            "elapsed_s": 3,
        }
        for mode in ("review", "implementation")
    ]
    rows.append(
        {"kind": "verdict", "source": "review", "ts": 100, "job_id": "implementation", "verdict": "accept"}
    )
    assert "seconds/task=6.0, tokens/task=unknown" in feedback.coverage(rows, 110)[1]


def test_night_report_offline_no_remote_leakage(tmp_path, monkeypatch):
    import json

    root = tmp_path / "night"
    root.mkdir()
    monkeypatch.setattr(feedback.hw_scores, "read_records", list)
    monkeypatch.setattr(hw_events, "iter_events", lambda **kw: [])
    data = {
        "sig": SIG,
        "accepted": True,
        "reason": "PR created: https://github.com/Vostos007/hollywool-agents/pull/602",
    }
    (root / "iterations.jsonl").write_text("bad\n" + json.dumps(data))
    (tmp_path / "notes-pass").mkdir()
    (tmp_path / "notes-pass" / "last.json").write_text(
        json.dumps(
            {"results": [{"repo": "Vostos007/hollywool-agents", "status": "skip", "unmatched_count": 1}]}
        )
    )
    calls = []

    def run(argv, timeout):
        calls.append(argv)
        return 1, "", "private input"

    result = "\n".join(feedback.report(root, tmp_path, run, 123))
    # третий вызов — один запрос слитых PR для трёх сигналов статьи (hw_signals); git после
    # отказа gh не вызывается
    assert len(calls) == 3 and "private input" not in result
    assert calls[2][:3] == ["gh", "pr", "list"]
    assert "#602 unknown" in result and "unmatched" in result
    assert "Откаты и время до решения: неизвестно (gh не ответил)" in result


def test_feedback_candidates_require_confirmed_distinct_jobs_and_reconcile():
    sigs = ("a" * 12, "b" * 12, "c" * 12)
    jobs = {str(i): {"status": "ok" if i >= 6 else "failed", "work_kind": "bugfix"}
            for i in range(9)}
    events = [
        {"job_id": str(i), "sig": sigs[i // 2], "class": "failed", "stderr_tail": "fixture assertion"}
        for i in range(6)
    ]
    events += [dict(events[0]), dict(events[2], job_id="other-project"),
               dict(events[4], job_id="6", stderr_tail="")]
    checks = []

    def known(key):
        checks.append(key)
        return key.endswith(sigs[1])

    lines = feedback.follow_up_candidates(jobs, {"6": "return", "7": "return", "8": "return"},
                                          events, {sigs[0]}, known)
    assert checks == [f"feedback:{sigs[1]}", f"feedback:{sigs[2]}", "feedback:return:bugfix"]
    assert lines == [
        f"- Review candidate feedback:{sigs[2]}: 2 failed jobs. Require a sanitized red-green regression.",
        "- Review candidate feedback:return:bugfix: 3 successful jobs returned. Review sampled receipts.",
    ]


def test_feedback_candidate_holds_when_queue_or_notes_are_unavailable():
    jobs = {str(i): {"status": "ok", "work_kind": "bugfix"} for i in range(3)}
    assert feedback.follow_up_candidates(jobs, dict.fromkeys(jobs, "return"), [], set(), lambda _: None) == [
        "- Feedback candidates pending queue and notes reconciliation."
    ]


def test_effect_keeps_risk_cohorts_separate():
    base = {"agent": "a", "model": "m", "work_kind": "bugfix", "task_type": "code"}
    events = [
        dict(base, job_id="before", release_sha=BEFORE, sig=SIG, risk="high"),
        dict(base, job_id="after", release_sha=AFTER, sig="e" * 12, risk="low"),
    ]
    assert "pending" in feedback.effect(SIG, FIX, events, [AFTER, FIX, BEFORE])


def test_reconciliation_checks_exact_markers_and_reports_unavailable_notes():
    calls = []

    def run(argv, timeout):
        calls.append(tuple(argv[:3]))
        if argv[0] == "gh":
            return 0, '[{"body":"Existing work feedback:aaaaaaaaaaaa and feedback:aaaaaaaaaaaa-extra"}]', ""
        return 1, "repo | owner | branch | claims\n", ""

    known = feedback._reconciler(run)
    assert known("feedback:aaaaaaaaaaaa") is True
    assert known("feedback:bbbbbbbbbbbb") is False
    assert calls == [("gh", "issue", "list"), ("hw-board", "owner", "feedback:bbbbbbbbbbbb")]
    assert feedback._reconciler(lambda *a, **k: (1, "", "private"))("feedback:aaaaaaaaaaaa") is None


def test_effort_compares_same_jobs_as_error_frequency_without_filling_gaps():
    common = dict(work_kind="check", agent="worker", model="m", risk="low", task_type="review")
    rows = [dict(common, job_id="1", release_sha=BEFORE, sig=SIG, elapsed_s=60),
            dict(common, job_id="2", release_sha=BEFORE, sig=SIG, elapsed_s=120),
            dict(common, job_id="3", release_sha=AFTER, sig="e" * 12, elapsed_s=40),
            dict(common, job_id="4", release_sha=AFTER, sig=SIG, elapsed_s=7200, model="other")]
    def summary():
        return feedback.effect(SIG, FIX, rows + rows, [AFTER, FIX, BEFORE])
    assert "median seconds/run 90.0 -> 40.0" in summary()
    assert "sparse" in summary()
    for bad in (None, -1, True, float("inf")):
        rows[0]["elapsed_s"] = bad
        assert "median seconds/run unknown -> 40.0" in summary()


def test_job_runtime_is_visible_before_human_verdicts_without_inventing_approval():
    template = dict(kind="run", repo="hollywool-agents", task_mode="implementation",
                    work_kind="check", ts=100, status="ok")
    rows = [dict(template, job_id="one", elapsed_s=25),
            dict(template, job_id="two", elapsed_s=55),
            dict(template, job_id="three", elapsed_s=999, repo="other")]
    lines = feedback.coverage(rows + rows, 102)
    assert "median seconds/run=40.0" in lines[0]
    assert "explicit verdicts=0" in lines[0] and len(lines) == 1
    rows[0].pop("elapsed_s")
    assert "median seconds/run=unknown" in feedback.coverage(rows, 102)[0]


def test_pooled_speed_can_improve_even_when_each_matched_group_is_slower():
    rows = []
    for model, before, after in (("fast", [1], [2] * 5), ("slow", [90] * 5, [100])):
        for sha, times in ((BEFORE, before), (AFTER, after)):
            for elapsed in times:
                rows.append(dict(work_kind="check", agent="worker", model=model, sig=SIG,
                                 job_id=str(len(rows)), elapsed_s=elapsed, release_sha=sha))
    line = feedback.effect(SIG, FIX, rows, [AFTER, FIX, BEFORE])
    assert "pooled median seconds/run 90.0 -> 2.0" in line
    assert "group medians faster=0, slower=2, unchanged=0, unknown=0" in line
    rows[0]["elapsed_s"] = None
    assert "slower=1, unchanged=0, unknown=1" in feedback.effect(SIG, FIX, rows, [AFTER, FIX, BEFORE])
