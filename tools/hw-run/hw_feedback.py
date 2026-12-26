"""Bounded follow-up of night proposals and private snapshots. Never decides admission."""

import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

import hw_events
import hw_feedback_eval
import hw_paired_trials
import hw_qualitative_eval
import hw_scores
import notes_debt


# Reviewed transfers only. Never infer a replacement from similar branch names,
# free-form PR text or a closed state. See the closing comment on #602 and #613.
def _transfers():
    path = Path(__file__).with_name("night_transfers.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        int(n): successor
        for n, successor in data.items()
        if re.fullmatch("[1-9][0-9]{0,8}", n) and type(successor) is int and int(n) < successor < 10**9
    }


try:
    TRANSFERS = _transfers()
    TRANSFERS_READY = True
except (OSError, ValueError, AttributeError, RecursionError):
    TRANSFERS = {}
    TRANSFERS_READY = False
URL = re.compile(r"https://github\.com/Vostos007/hollywool-agents/pull/([1-9][0-9]{0,8})$", re.IGNORECASE)
SHA = re.compile("[0-9a-f]{40}")
SIG = re.compile("[0-9a-f]{12}")
WEEK = 7 * 86400
PROJECT = "hollywool-agents"
PROJECT_SLUG = "Vostos007/hollywool-agents"
DEBT_SCAN_LIMIT = 40


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _recent(row, now):
    ts = row.get("ts")
    return _number(ts) and now - WEEK <= ts <= now


def proposals(records):
    for record in records:
        if record.get("accepted") is not True:
            continue
        match = URL.search(str(record.get("reason")))
        if match and SIG.fullmatch(str(record.get("sig"))):
            yield int(match[1]), record["sig"]


def fetch(numbers, run):
    """One bounded query against the project. Omitted nodes remain unknown."""
    if not numbers:
        return {}
    fields = " ".join(f"p{n}:pullRequest(number:{n}){{state mergeCommit{{oid}}}}" for n in sorted(numbers))
    query = 'query{repository(owner:"Vostos007",name:"hollywool-agents"){' + fields + "}}"
    rc, body, _ = run(["gh", "api", "graphql", "-f", "query=" + query], timeout=12)
    if rc:
        return {}
    data = json.loads(body)["data"]["repository"]
    result = {}
    for number in numbers:
        node = data.get(f"p{number}") or {}
        state = node.get("state")
        if state in ("MERGED", "OPEN", "CLOSED"):
            sha = (node.get("mergeCommit") or {}).get("oid")
            result[number] = state, sha if SHA.fullmatch(str(sha)) else None
    return result


def _duration(rows):
    values = [row.get("elapsed_s") for row in rows]
    if not values or any(not _number(v) or not 0 <= v < 1e100 for v in values):
        return None
    return median(values)


def _median_seconds(rows):
    duration = _duration(rows)
    return "unknown" if duration is None else f"{duration:.1f}"


def _group_trends(pairs):
    counts = Counter()
    for before, after in pairs:
        old, new = _duration(before), _duration(after)
        if old is None or new is None:
            counts["unknown"] += 1
        elif new < old:
            counts["faster"] += 1
        elif new > old:
            counts["slower"] += 1
        else:
            counts["unchanged"] += 1
    return ", ".join(f"{key}={counts[key]}" for key in ("faster", "slower", "unchanged", "unknown"))


def effect(sig, fix, events, history):
    """Compare only overlapping agent/model/work-kind cohorts on known main revisions."""
    pending = "effect pending"
    if not fix or fix not in history:
        return pending
    pivot = history.index(fix)
    side = {sha: int(i <= pivot) for i, sha in enumerate(history)}
    groups = defaultdict(lambda: [[], []])
    seen = set()
    for e in events:
        sha, job = e.get("release_sha"), e.get("job_id")
        key = tuple(e.get(k) for k in ("agent", "model", "work_kind"))
        if not all(isinstance(v, str) and v for v in (*key, job, sha)):
            continue
        risk, task_type = (e.get(k) for k in ("risk", "task_type"))
        key += tuple(value if isinstance(value, str) else "unknown" for value in (risk, task_type))
        if sha not in side or job in seen or not SIG.fullmatch(str(e.get("sig"))):
            continue
        seen.add(job)
        groups[key][side[sha]].append(e)
    pairs = {key: pair for key, pair in groups.items() if all(pair)}
    if not pairs:
        return pending
    totals = [[e for pair in pairs.values() for e in pair[i]] for i in (0, 1)]
    counts = [sum(e["sig"] == sig for e in cohort) for cohort in totals]
    rates = [
        f"{count}/{len(cohort)} ({100 * count / len(cohort):.1f} per 100)"
        for count, cohort in zip(counts, totals)
    ]
    elapsed = " -> ".join(_median_seconds(cohort) for cohort in totals)
    unknown_risk = sum(key[3] == "unknown" for key in pairs)
    quality = "sparse, effect pending" if min(map(len, totals)) < 10 else "descriptive only"
    return (
        f"{' -> '.join(rates)}, groups={len(pairs)}, risk unknown groups={unknown_risk}, {quality}; "
        f"pooled median seconds/run {elapsed}, group medians {_group_trends(pairs.values())}; "
        "monetary cost and rollback rate unknown"
    )


def outcomes(records, prs, events, history, numbers=None):
    groups = defaultdict(set)
    for n, sig in proposals(records):
        if numbers is not None and n not in numbers:
            continue
        target = TRANSFERS.get(n, n) if prs.get(n, (None,))[0] == "CLOSED" else n
        groups[target, sig].add(n)
    lines = []
    for (target, sig), sources in sorted(groups.items()):
        state, sha = prs.get(target, ("unknown", None))
        link = ",".join(f"#{n}" for n in sorted(sources))
        if target not in sources:
            link += f" -> #{target}"
        result = effect(sig, sha, events, history) if state == "MERGED" else "effect pending"
        lines.append(f"- {sig} {link} {state} {(sha or '')[:12]} · {result}")
    return lines


def _score_evidence(rows, now):
    jobs = {
        r["job_id"]: r
        for r in rows
        if r.get("kind") == "run"
        and r.get("job_id")
        and r.get("repo") == PROJECT
        and r.get("task_mode") == "implementation"
        and r.get("work_kind") != "council"
        and _recent(r, now)
    }
    verdicts = {
        r["job_id"]: r.get("verdict")
        for r in rows
        if r.get("kind") == "verdict"
        and r.get("job_id") in jobs
        and r.get("source") not in ("pr_merge", "pr_sequence")
        and r.get("verdict") in ("accept", "return")
        and _number(r.get("ts")) and jobs[r["job_id"]]["ts"] <= r["ts"] <= now
    }
    return jobs, verdicts


def coverage(rows, now):
    jobs, verdicts = _score_evidence(rows, now)
    linked = sum(bool(j.get("task_id")) for j in jobs.values())
    unknown = sum(j.get("tokens") is None for j in jobs.values())
    estimated = sum(j.get("tokens_source") == "estimated" for j in jobs.values())
    returned = [jobs[j] for j, v in verdicts.items() if v == "return"]
    lines = [
        (
            f"- 7d implementation jobs={len(jobs)}, task IDs={linked}, explicit verdicts={len(verdicts)}, "
            f"returns={len(returned)}, tokens unknown={unknown}, estimated={estimated}, "
            f"median seconds/run={_median_seconds(jobs.values())} "
            "(all statuses, unknown if any duration is missing or invalid)."
        )
    ]
    accepted = {jobs[j]["task_id"] for j, v in verdicts.items() if v == "accept" and jobs[j].get("task_id")}
    attempts = [
        r
        for r in rows
        if r.get("kind") == "run"
        and r.get("repo") == PROJECT
        and r.get("task_id") in accepted
        and r.get("work_kind") != "council"
        and _recent(r, now)
    ]
    if attempts:

        def per_task(field):
            if any(not _number(r.get(field)) for r in attempts):
                return "unknown"
            return str(round(sum(r[field] for r in attempts) / len(accepted), 1))

        lines.append(
            f"- Explicitly accepted tasks={len(accepted)}, linked runs={len(attempts)} "
            f"(7d including reviews and retries), seconds/task={per_task('elapsed_s')}, "
            f"tokens/task={per_task('tokens')}, monetary cost unknown."
        )
    return lines


def follow_up_candidates(jobs, verdicts, events, existing, known):
    """Report one candidate per observed issue after exact-key reconciliation."""
    failures = defaultdict(set)
    for event in events:
        job_id, sig = event.get("job_id"), event.get("sig")
        tail = event.get("stderr_tail")
        if (
            jobs.get(job_id, {}).get("status") == "failed"
            and event.get("class") == "failed"
            and event.get("reason") not in ("auth", "blocked", "cancelled", "limit")
            and isinstance(tail, str) and tail.strip()
            and isinstance(sig, str) and SIG.fullmatch(sig) and sig not in existing
        ):
            failures[sig].add(job_id)
    returned = Counter(
        job.get("work_kind") for job_id, job in jobs.items()
        if job.get("status") == "ok" and verdicts.get(job_id) == "return"
        and job.get("work_kind") in hw_scores.WORK_KINDS
    )
    candidates = [
        (f"feedback:{sig}", f"{len(ids)} failed jobs. Require a sanitized red-green regression.")
        for sig, ids in sorted(failures.items(), key=lambda item: (-len(item[1]), item[0]))
        if len(ids) >= 2
    ]
    candidates += [
        (f"feedback:return:{kind}", f"{n} successful jobs returned. Review sampled receipts.")
        for kind, n in sorted(returned.items(), key=lambda item: (-item[1], item[0])) if n >= 3
    ]
    lines = []
    for key, evidence in candidates[:6]:
        tracked = known(key)
        if tracked is None:
            return ["- Feedback candidates pending queue and notes reconciliation."]
        if not tracked:
            lines.append(f"- Review candidate {key}: {evidence}")
    return lines


def _reconciler(run):
    notes = None

    def known(key):
        nonlocal notes
        if notes is None:
            rc, body, _ = run(
                ["gh", "issue", "list", "--repo", PROJECT_SLUG, "--label", notes_debt.LABEL,
                 "--state", "open", "--json", "body", "--limit", str(DEBT_SCAN_LIMIT)],
                timeout=12,
            )
            if rc:
                return None
            try:
                rows = json.loads(body)
                if not isinstance(rows, list) or len(rows) >= DEBT_SCAN_LIMIT:
                    return None
                notes = "\n".join(row["body"] for row in rows)
            except (TypeError, KeyError, ValueError, RecursionError):
                return None
        pattern = rf"(?<![\w:-]){re.escape(key)}(?![\w:-])"
        if re.search(pattern, notes):
            return True
        rc, output, _ = run(["hw-board", "owner", key, "--repo", PROJECT], timeout=5)
        if rc == 0:
            return bool(re.search(pattern, output))
        if rc == 1 and output.startswith("repo | owner | branch | claims"):
            return False
        return None

    return known


def report(root, repo, run, now):
    lines = ["", "## Night follow-up (advisory)"]
    if not TRANSFERS_READY:
        lines.append("- Night transfer map unavailable. Only original PRs are shown.")
    scores = hw_scores.read_records()
    lines.extend(coverage(scores, now))
    try:
        import hw_outcome_cli
        lines.extend(hw_outcome_cli.nightly(root.parent / "outcomes", scores, repo=repo))
    except ImportError:
        lines.append("- Product evidence module unavailable.")
    jobs, verdicts = _score_evidence(scores, now)
    project_runs = {
        r["job_id"]: r for r in scores
        if r.get("kind") == "run" and r.get("repo") == PROJECT and r.get("job_id")
        and r.get("task_mode") == "implementation"
    }
    events = [
        dict(event, task_type=project_runs[event["job_id"]].get("task_type"))
        for event in hw_events.iter_events(hours=24 * 14)
        if event.get("job_id") in project_runs
    ]
    records = []
    path = root / "iterations.jsonl"
    if path.is_file() and not path.is_symlink():
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 512 * 1024))
            for line in stream:
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(row, dict):
                    records.append(row)
        numbers = set(sorted({n for n, _ in proposals(records)})[-32:])

        def skip_code(r):
            if r.get("skip_code"):
                return r["skip_code"]
            if r.get("skipped") == "база красная: код pytest 124":
                return "baseline_timeout"
            if r.get("skipped") == "пустой образец ошибки":
                return "missing_sample"
            if str(r.get("skipped")).startswith("база красная:"):
                return "baseline_red"

        signals = Counter(
            skip_code(r)
            for r in records
            if _recent(r, now)
        )
        lines.append(
            f"- 7d test queue timeouts={signals['queue_timeout']}, "
            f"baseline timeouts={signals['baseline_timeout']}, "
            f"post-worker timeouts={signals['branch_timeout']+signals['red_timeout']+signals['collection_timeout']}, "
            f"red bases={signals['baseline_red']}, missing samples={signals['missing_sample']}."
        )
        if signals["queue_timeout"] >= 2:
            lines.append("- Review candidate: tests never started, the queue stayed full. Check slot holders.")
        if signals["baseline_timeout"] >= 2:
            lines.append(
                "- Review candidate: recurring baseline timeouts. Check permit waits and run duration."
            )
        if signals["missing_sample"]:
            lines.append("- Review candidate: add a sanitized reproducer before attempting a fix.")
        if numbers:
            try:
                prs = fetch(numbers | {TRANSFERS[n] for n in numbers if n in TRANSFERS}, run)
            except (TypeError, KeyError, ValueError, AttributeError):
                prs = {}
            rc, log, _ = run(
                ["git", "-C", str(repo), "rev-list", "--first-parent", "-512", "origin/main"], timeout=5
            )
            history = log.splitlines() if not rc else []
            lines.extend(outcomes(records, prs, events, history, numbers))
    lines.extend(follow_up_candidates(jobs, verdicts, events, {s for _, s in proposals(records)}, _reconciler(run)))
    notes = root.parent / "notes-pass" / "last.json"
    if notes.is_file() and not notes.is_symlink() and notes.stat().st_size <= 256 * 1024:
        try:
            rows = json.loads(notes.read_bytes())["results"]
            if any(
                r.get("repo") == "Vostos007/hollywool-agents"
                and r.get("status") == "skip"
                and r.get("unmatched_count", 0) > 0
                for r in rows
            ):
                lines.append("- Last notes-pass skipped unmatched closure IDs. Reconcile before publishing.")
        except (ValueError, KeyError, TypeError, AttributeError):
            lines.append("- Notes-pass evidence unavailable.")
    lines.extend(hw_feedback_eval.report(root / "evaluation.jsonl"))
    lines.extend(hw_paired_trials.report(root))
    lines.extend(hw_qualitative_eval.report(root))
    try:  # три сигнала статьи (канон continuous-improvement п.4); сбой не роняет отчёт
        import hw_signals
        lines.extend(hw_signals.report(repo, run, now))
    except Exception:  # noqa: BLE001
        lines.append("- Article signals unavailable. No effect inferred.")
    return lines
