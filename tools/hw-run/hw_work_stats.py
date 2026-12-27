"""Native usage metering and an opt-in work report. No routing input or journal writes."""
from __future__ import annotations

import json
import os
import re
import stat
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from statistics import median

import hw_scores as scores

META_BUDGET = 192 * 1024**2
LOG_BUDGET = 512 * 1024**2
ENTRY_LIMIT = 25_000
LINE_LIMIT = 1024**2
EVENT_LIMIT = 100_000
PART_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
PI_APIS = {"openai-completions", "openai-responses", "openai-codex-responses",
           "azure-openai-responses", "anthropic-messages", "google-generative-ai", "google-vertex"}
TERMINAL = ("done", "failed", "cancelled", "lost", "partial", "blocked", "refused", "timeout", "stalled")
COMPONENTS = ("input", "cache_read", "cache_write", "output")
FIELDS = (*COMPONENTS, "reasoning_in_output", "total")
USAGE_VERSION = 1
FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC


@contextmanager
def _dir(path, parent=None):
    fd = os.open(path, FILE_FLAGS | os.O_DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@dataclass
class Budget:
    left: int
    exhausted: bool = False

    def open(self, directory, name, limit):
        fd = os.open(name, FILE_FLAGS, dir_fd=directory)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
                raise ValueError("not a bounded regular file")
            if st.st_size > self.left:
                self.exhausted = True
                raise ValueError("report budget exhausted")
            self.left -= st.st_size
            return os.fdopen(fd, "rb"), st.st_size
        except BaseException:
            os.close(fd)
            raise


def _unique_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _json(raw):
    return json.loads(raw, object_pairs_hook=_unique_object)


def _receipt(fd, file, budget):
    """None = malformed or unreadable; {} = absent (historical or unfinished job)."""
    try:
        handle, size = budget.open(fd, file, scores.REPORT_RESULT_LIMIT)
        with handle:
            data = _json(handle.read(size))
        return data if isinstance(data, dict) and data else None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        return None


def _obj(value):
    return value if isinstance(value, dict) else {}


def _match(pattern, value):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _text(value, limit):
    return value if value and scores._text_ok(value, limit) else None


def _epoch(value):
    return value if type(value) in (float, int) and 0 < value <= scores.NUMBER_LIMITS["ts"][1] else None


def parse_cutoff(value):
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.tzinfo is not None and (ts := _epoch(date.timestamp())) is not None:
            return ts
    except (ValueError, OverflowError, OSError):
        pass
    raise scores.ScoresError("граница отчёта: нужна дата и время ISO 8601 с часовым поясом")


def _review_links(fd, name, mode, request, result, budget):
    link = request.get("reviewed_job_id")
    admission = request.get("review_admission")
    extra = _receipt(fd, "review_authors.json", budget) if mode == "review" and isinstance(admission, dict) else {}
    if link is not None:
        if (extra != {} or mode != "review" or not _match(scores.JOB_NAME_RE, link)
                or result.get("reviewed_job_id", link) != link):
            return ()
        return (link,)
    if extra == {} and result.get("reviewed_job_id") is None:
        return None  # No attribution claim.
    extra = extra or {}
    authors = extra.get("author_jobs")
    if (extra.get("job_id") == name and extra.get("sha") == result.get("head_start")
            and result.get("review_admission") == admission
            and isinstance(authors, list) and 1 <= len(authors) <= 32
            and all(_match(scores.JOB_NAME_RE, author) for author in authors)
            and len(set(authors)) == len(authors)):
        return tuple(authors)
    return ()


def _job(fd, name, ts, budget, follow_up):
    request = _receipt(fd, "request.json", budget)
    result = _receipt(fd, "result.json", budget)
    if not request and not result:
        return None
    invalid = (request is None or result is None)
    request, result = request or {}, result or {}
    mode, req_mode = result.get("mode"), request.get("task_mode")
    if (result.get("job_id", name) != name or mode is not None and req_mode is not None and mode != req_mode
            or any(request.get(k) and result.get(k) and request[k] != result[k] for k in ("repo", "workdir"))):
        invalid = True
    mode = mode if mode is not None else req_mode
    if mode not in ("review", "implementation"):
        invalid = True
    links = _review_links(fd, name, mode, request, result, budget)
    if mode != "review" and links is not None:
        invalid = True
    task = scores.receipt_task_id(request, result)
    kind = result.get("work_kind") or request.get("work_kind")
    # The folder clock is the immutable admission time; started_at in the root result can be a retry.
    return {"id": name, "ts": ts, "mode": mode, "invalid": invalid, "is_council": kind == "council",
            "task_id": None if invalid else task, "links": links,
            "invalid_task": task is None and any(data.get("task_id") is not None for data in (request, result)),
            "workdir": _text(result.get("workdir") or request.get("workdir"), 4096),
            "repo": _text(result.get("repo") or request.get("repo"), 256),
            "branch": _text(result.get("branch"), 256),
            "head": _match(scores.FULL_SHA_RE, result.get("head_end")),
            "base": _match(scores.FULL_SHA_RE, result.get("head_start")),
            "started": _epoch(result.get("started_at")), "has_result": bool(result),
            "legacy_end": _prior_end(result), "meter": _meter(result),
            "retry_hints": _retry_hints(result, follow_up)}


def _scan(root, follow_up, budget, coverage):
    # Sweep retained metadata only on explicit report. Newest first for budgeted reads.
    names = []
    with os.scandir(root) as entries:
        for i, entry in enumerate(entries):
            if i == ENTRY_LIMIT:
                coverage["directory_limit_reached"] = True
                break
            if (ts := scores._job_epoch(entry.name)) is not None and ts <= follow_up:
                names.append((ts, entry.name))
    jobs = {}
    for ts, name in sorted(names, reverse=True):
        if budget.exhausted:
            coverage["skipped_job_dirs"] += 1
            continue
        try:
            with _dir(name, root) as folder:
                job = _job(folder, name, ts, budget, follow_up)
        except OSError:
            job = None
        if job is None:
            coverage["unreadable_job_dirs"] += 1
        elif not job["is_council"]:
            jobs[name] = job
            coverage["invalid_job_receipts"] += int(job["invalid"] or job["invalid_task"])
        else:
            coverage["council_job_dirs_excluded"] += 1
    return jobs


def _number(value):
    if type(value) is not int or not 0 <= value <= scores.MAX_TOKENS:
        raise ValueError("invalid token count")
    return value


def codex_usage(tokens):
    """(input без кеша, cache_read, cache_write, output, reasoning_in_output, total) одного
    события turn.completed: input_tokens ВКЛЮЧАЕТ cached_input_tokens, reasoning — часть
    output (codex-rs TokenUsage; живой stdout и rollouts 26.12: total = input + output).
    Объявленный total_tokens, если назван, сверяется с input_tokens + output_tokens
    (как declared_total у Pi): расхождение — негодный счётчик; поля нет — прежний путь."""
    reads = _number(tokens.get("cached_input_tokens") or 0)
    writes = _number(tokens.get("cache_write_input_tokens") or 0)
    total_input = _number(tokens.get("input_tokens"))
    output = _number(tokens.get("output_tokens"))
    reasoning = _number(tokens.get("reasoning_output_tokens") or 0)
    declared = _number(tokens["total_tokens"]) if "total_tokens" in tokens else None
    uncached = total_input - reads
    total = uncached + reads + writes + output
    if (uncached < 0 or reasoning > output or not total
            or declared is not None and declared != total_input + output):
        raise ValueError("codex usage components do not add up")
    return (uncached, reads, writes, output, reasoning, total)


def agy_usage(tokens):
    """То же для итогового конверта agy: input_tokens уже без кеша, output_tokens включает
    thinking_tokens, кеша записи нет (docs/antigravity headless + живой итог 26.12)."""
    uncached = _number(tokens.get("input_tokens"))
    reads = _number(tokens.get("cache_read_tokens") or 0)
    output = _number(tokens.get("output_tokens"))
    reasoning = _number(tokens.get("thinking_tokens") or 0)
    total = uncached + reads + output
    if reasoning > output or not total:
        raise ValueError("agy usage components do not add up")
    return (uncached, reads, 0, output, reasoning, total)


def _normalized(cli, event):
    if cli == "codex":
        return codex_usage(_obj(event.get("usage"))), True
    if cli == "agy":
        return agy_usage(_obj(event.get("usage"))), event.get("status") == "SUCCESS"
    if cli == "pi":
        msg = _obj(event.get("message"))
        api = msg.get("api")
        if msg.get("role") != "assistant" or not isinstance(api, str) or api not in PI_APIS:
            raise ValueError("unsupported Pi message")
        tokens = _obj(msg.get("usage"))
        reads, writes = _number(tokens.get("cacheRead")), _number(tokens.get("cacheWrite"))
        output = _number(tokens.get("output"))  # includes thinking in installed Pi
        reason = tokens.get("reasoning")
        reasoning = _number(reason) if reason is not None else None
        declared_total = _number(tokens.get("totalTokens"))
        terminal_ok = msg.get("stopReason") in ("stop", "length", "toolUse")
    else:
        # Both verified versions export part.tokens, from different step producers.
        # In these clients, visible output already excludes reasoning.
        finish = _obj(event.get("part"))
        tokens = _obj(finish.get("tokens"))
        cache = _obj(tokens.get("cache"))
        reads, writes = _number(cache.get("read")), _number(cache.get("write"))
        reasoning = _number(tokens.get("reasoning"))
        output = _number(tokens.get("output")) + reasoning
        declared_total = _number(tokens["total"]) if "total" in tokens else None
        terminal_ok = finish.get("reason") in ("stop", "length", "tool-calls")
    uncached = _number(tokens.get("input"))
    total = _number(uncached + reads + writes + output)
    if (not total or reasoning is not None and reasoning > output
            or declared_total is not None and total != declared_total):
        raise ValueError("zero sentinel or overlapping usage")
    return (uncached, reads, writes, output, reasoning, total), terminal_ok


def native_cli(argv):
    if not isinstance(argv, list) or not 1 <= len(argv) <= 256 or not all(isinstance(s, str) for s in argv):
        return None
    cli = Path(argv[0]).name
    if cli == "pi" and any(pair in (("--mode", "json"), ("--mode", "rpc")) for pair in pairwise(argv)):
        return cli
    if cli in ("opencode", "opencode2") and ("--format", "json") in pairwise(argv):
        return cli
    # codex exec --json печатает JSONL события, agy --output-format json — итоговый конверт
    if cli == "codex" and "--json" in argv and "exec" in argv[1:2]:
        return cli
    if cli == "agy" and ("--output-format", "json") in pairwise(argv):
        return cli
    return None


class NativeTurns:
    """Single native stdout stream. Cumulative snapshots are never usage events."""
    def __init__(self, cli):
        self.cli = cli
        self.turns = {}
        self.unusable = set()
        self.waiting = set()
        self.messages = set()
        self.session = None
        self.last = None
        self.turn = 0
        self.final = False
        self.partial = False
        self.lines = 0
        self.stopped = False
        self.duplicate = False

    def _object(self, pairs):
        event = dict(pairs)  # Keep the legacy last-key-wins parse, but not for native usage.
        self.duplicate |= len(event) != len(pairs)
        return event

    def skips(self, head):
        """Длинная строка Codex `item.*` (вывод инструмента, ответ) расхода не несёт: её пропуск
        не делает счёт неполным. Любая другая длинная строка останавливает нативный учёт."""
        return self.cli == "codex" and re.match(rb'\s*\{\s*"type"\s*:\s*"item\.', head) is not None

    def decode(self, raw):
        self.lines += 1
        if self.lines > EVENT_LIMIT or len(raw) > LINE_LIMIT or not raw.endswith(b"\n"):
            self.stopped = self.partial = True
        if self.stopped:
            return json.loads(raw)
        self.duplicate = False
        try:
            event = json.loads(raw, object_pairs_hook=self._object)
        except (ValueError, RecursionError):
            self.partial |= bool(raw.strip())
            raise
        if isinstance(event, dict) and not self.duplicate:
            self.add(event)
        else:
            self.partial = True
        return event

    def add(self, event):
        kind = event.get("type")
        if self.cli == "pi":
            if kind == "agent_start":
                self.final = False
            elif kind == "agent_end":
                self.final = True
            elif kind == "turn_start":
                self.partial |= bool(self.waiting)
                self.waiting.add("pi")
                self.turn += 1
                self.final = False
            elif kind in ("auto_retry_start", "auto_compaction_start", "compaction_start", "session_compact"):
                self.partial = True
            if kind != "turn_end":
                return
            msg = _obj(event.get("message"))
            response_id = _match(PART_ID, msg.get("responseId"))
            key = (("response", _text(msg.get("provider"), 96), _text(msg.get("model"), 96), response_id)
                   if response_id else ("turn", self.turn))
            if not self.waiting and key != self.last:
                self.partial = True
                return  # A second turn_end cannot add another response without a new turn.
            self.waiting.clear()
        elif self.cli == "codex":
            # exec --json: один ход = одно событие turn.completed с расходом этого хода
            if kind in ("error", "turn.failed"):
                self.partial = True
            if kind != "turn.completed":
                return
            self.turn += 1
            key = ("turn", self.turn)
            self.final = True
        elif self.cli == "agy":
            # --output-format json: единственный конверт с полем usage в конце запуска
            if not isinstance(event.get("usage"), dict):
                return
            key = ("envelope",)
            self.final = True
        else:
            if kind in ("error", "retry"):
                self.partial = True
            if kind not in ("step_start", "step_finish", "text", "reasoning"):
                return
            part = _obj(event.get("part"))
            session = _match(PART_ID, event.get("sessionID"))
            message = _match(PART_ID, part.get("messageID"))
            if (not session or session != part.get("sessionID") or not message
                    or self.session not in (None, session) or part.get("type") != kind.replace("_", "-")):
                self.partial = True
                return
            self.session = session
            if kind == "step_start":
                self.partial |= message in self.waiting
                self.waiting.add(message)
                self.messages.add(message)
                self.final = False
                return
            if kind in ("text", "reasoning"):
                if message not in self.messages:
                    self.waiting.add(message)  # notably v2 can end without a matching step_finish
                return
            key = _match(PART_ID, part.get("id"))
            if key is None:
                self.partial = True
                return
            if key not in self.turns and message not in self.waiting and (
                self.cli == "opencode" or message not in self.messages
            ):
                self.partial = True
            self.waiting.discard(message)
            self.final = part.get("reason") in ("stop", "length")
        self.last = key
        try:
            values, terminal_ok = _normalized(self.cli, event)
        except ValueError:
            values, terminal_ok = None, False
        self.partial |= not terminal_ok
        if values is None or key in self.turns and self.turns[key] != values:
            self.turns.pop(key, None)
            self.unusable.add(key)
            self.partial = True
        elif key not in self.unusable:
            self.turns[key] = values

    def read(self, handle, size):
        for _ in range(EVENT_LIMIT):
            if not size:
                break
            raw = handle.readline(min(size, LINE_LIMIT + 1))
            if len(raw) > LINE_LIMIT and self.skips(raw):
                size -= len(raw)
                while size and raw and not raw.endswith(b"\n"):
                    raw = handle.readline(min(size, LINE_LIMIT + 1))
                    size -= len(raw)
                continue
            if len(raw) > LINE_LIMIT or not raw.endswith(b"\n"):
                break  # Never reinterpret a fragment of a long line as an event.
            size -= len(raw)
            try:
                self.decode(raw)
            except (ValueError, RecursionError):
                continue
        return self.totals(unread=bool(size))

    def totals(self, *, unread=False):
        totals = Counter()
        for values in self.turns.values():
            totals.update({field: value for field, value in zip(FIELDS, values) if value is not None})
        if totals["total"] > scores.MAX_TOKENS:
            return Counter(), True
        return totals, bool(self.partial or unread or self.waiting or not self.final)


def _captured_usage(capture):
    capture = _obj(capture)
    totals = _obj(capture.get("totals"))
    partial = capture.get("partial")
    children = capture.get("child_sessions")  # потомки Codex: может не быть (старые квитанции)
    if (type(capture.get("version")) is int and capture["version"] == USAGE_VERSION
            and type(partial) is bool and totals.keys() <= set(FIELDS)
            and (children is None or type(children) is int and children >= 0)):
        try:
            if (all(_number(n) >= 0 for n in totals.values())
                    and _number(totals.get("total")) == sum(_number(totals.get(k)) for k in COMPONENTS) > 0
                    and totals.get("reasoning_in_output", 0) <= totals["output"]):
                return totals, partial
        except ValueError:
            pass
    return {}, True


@dataclass
class Usage:
    measured: Counter
    counts: Counter

    @classmethod
    def empty(cls):
        return cls(Counter(), Counter())

    def add(self, other):
        self.measured.update(other.measured)
        self.counts.update(other.counts)

    def attempt(self, totals, complete=False, *, estimate=0, failed=False):
        self.counts["attempts"] += 1
        self.counts["failed_attempts"] += failed
        self.measured.update(totals)
        if "total" in totals:
            self.counts["complete_attempts" if complete else "partial_attempts"] += 1
            self.counts["reasoning_attempts"] += int("reasoning_in_output" in totals)
        else:
            self.counts["unknown_attempts"] += 1
            if estimate:
                self.counts["estimated_output"] += estimate
                self.counts["estimated_attempts"] += 1

    def data(self):
        return {**{k: self.counts[k] for k in ("jobs", "attempts", "complete_attempts", "partial_attempts",
                                             "unknown_attempts", "failed_attempts", "reasoning_attempts",
                                             "captured_attempts", "legacy_scanned_attempts")},
                "measured": {k: self.measured.get(k) for k in FIELDS},
                "estimated_output": self.counts.get("estimated_output"),
                "estimated_attempts": self.counts["estimated_attempts"]}


def _meter(result):
    # Retain only the numeric projection of the root receipt, not its answer or logs.
    answer = result.get("answer")
    estimate = (len(answer) + 3) // 4 if isinstance(answer, str) else 0
    capture = _captured_usage(result["native_usage"]) if "native_usage" in result else None
    return capture, estimate, result.get("status") == "failed"


def _usage_attempt(fd, usage, meter, valid, ended, meta, logs):
    if not valid or not ended:
        usage.attempt({})
        return
    capture, estimate, failed = meter
    totals, partial = {}, True
    if capture is not None:
        totals, partial = capture
        usage.counts["captured_attempts"] += bool(totals)
    elif cli := native_cli(_obj(_receipt(fd, "command.json", meta)).get("argv")):
        try:
            handle, size = logs.open(fd, "stdout.txt", scores.STDOUT_LIMIT_BYTES)
            with handle:
                usage.counts["legacy_scanned_attempts"] += 1
                totals, partial = NativeTurns(cli).read(handle, size)
        except (OSError, ValueError):
            pass
    usage.attempt(totals, not partial, estimate=estimate, failed=failed)


def _prior_end(result):
    start = _epoch(result.get("started_at"))
    elapsed = result.get("elapsed_s")
    if start is not None and type(elapsed) in (int, float) and 0 <= elapsed <= scores.NUMBER_LIMITS["elapsed_s"][1]:
        # elapsed includes preparation; using process start gives a conservative upper bound.
        return start + elapsed
    return None


def _retry_hints(result, follow_up):
    starts = set()
    expected = 0
    prior = result.get("prior_starts")
    if isinstance(prior, list) and len(prior) <= scores.MAX_PRIOR_STARTS:
        for pair in prior:
            ts = _epoch(pair[1]) if isinstance(pair, list) and len(pair) == 2 else None
            if ts is None:
                expected += 1
            elif ts <= follow_up:
                starts.add(ts)
    elif prior is not None:
        expected = 1
    elif isinstance(attempts := result.get("attempts"), list) and attempts:
        # Old receipts may list the final failed attempt too.
        expected = max(0, min(len(attempts), scores.MAX_PRIOR_STARTS + 1) - (result.get("status") != "ok"))
    return starts, expected, isinstance(prior, list)


def _job_usage(root, job, follow_up, meta, logs):
    usage = Usage.empty()
    usage.counts["jobs"] = 1
    finished = None
    archived_starts = set()
    expected_starts, expected, explicit_starts = job["retry_hints"]
    unidentified_archives = 0
    try:
        with _dir(job["id"], root) as fd:
            status = _receipt(fd, "status.json", meta)
            started = job["started"]
            valid_result = (job["has_result"] and not job["invalid"]
                            and (job["meter"][0] is None or started is not None))
            if valid_result:
                if (status and status.get("state") in TERMINAL
                        and ("started_at" not in status or _epoch(status["started_at"]) == started)):
                    finished = _epoch(status.get("finished_at"))
                if not status and status is not None:  # no status file in some old receipts
                    finished = job["legacy_end"]
            if finished is not None and finished < max(job["ts"], started or 0):
                finished = None
            for n in range(1, scores.MAX_PRIOR_STARTS + 1):
                try:
                    with _dir(f"attempt-{n}", fd) as attempt:
                        receipt = _receipt(attempt, "result.json", meta) or {}
                        t = _epoch(receipt.get("started_at")) if receipt.get("job_id") == job["id"] else None
                        if t is None:
                            unidentified_archives += 1
                            continue
                        if t > follow_up or t in archived_starts:
                            continue  # copied/repeated receipt is never a second physical attempt
                        archived_starts.add(t)
                        end = _prior_end(receipt)
                        _usage_attempt(attempt, usage, _meter(receipt), not job["invalid"],
                                       end is not None and end <= follow_up, meta, logs)
                except FileNotFoundError:
                    continue
                except OSError:
                    unidentified_archives += 1
            # Cancellation between retries can publish the archived result at the root again.
            root_attempt = started not in archived_starts and (started is None or started <= follow_up)
            missing = (len(expected_starts - archived_starts - {started}) + expected if explicit_starts
                       else max(0, expected - usage.counts["attempts"]))
            # An unreadable archive may be the same attempt as a missing prior start.
            for _ in range(max(missing, unidentified_archives)):
                usage.attempt({})
            if root_attempt:
                _usage_attempt(fd, usage, job["meter"], valid_result, finished is not None and finished <= follow_up,
                               meta, logs)
    except OSError:
        usage.attempt({})
    if not usage.counts["attempts"]:
        usage.attempt({})
    return usage, finished if finished is not None and finished <= follow_up else None


def _merge_eligible(jobs, finished):
    return {j["id"]: j for j in jobs if j["mode"] == "implementation" and j["task_id"]
            and j["head"] and j["base"] and j["head"] != j["base"] and j["id"] in finished}


def _verified_merges(eligible, finished, records, observations, follow_up):
    """Positive merge evidence only. A SHA-less PR score or a review proves no merge."""
    evidence = defaultdict(list)
    claims = defaultdict(set)
    for job in eligible.values():
        claims[job["repo"], job["head"]].add(job["task_id"])
    for row in records:
        job = eligible.get(row.get("job_id")) if isinstance(row.get("job_id"), str) else None
        at = _epoch(row.get("ts"))
        if (job is not None and row.get("kind") == "verdict" and row.get("source") == scores.PR_SOURCE
                and row.get("verdict") == "accept" and row.get("repo") == job["repo"]
                and job["repo"] not in (None, "unknown") and row.get("sha") == job["head"]
                and len(claims[job["repo"], job["head"]]) == 1
                and at is not None and finished[job["id"]] <= at <= follow_up):
            evidence[job["task_id"]].append({"source": "pr_merge_observed", "job_id": job["id"],
                                             "sha": job["head"], "ts": at, "merged_at": None})
    # Multiple tasks claiming the same commit cannot all consume a single merge as evidence.
    matches = defaultdict(list)
    inventories = {}
    for job in eligible.values():
        if job["workdir"] in observations and job["branch"]:
            origin, prs = observations[job["workdir"]]
            inventories[origin] = prs
            matches[origin, job["branch"], job["head"]].append(job)
    for origin, prs in inventories.items():
        for pr in prs[:scores.PR_LIMIT]:
            pr = _obj(pr)
            branch = _text(pr.get("headRefName"), 256)
            sha = _match(scores.FULL_SHA_RE, pr.get("headRefOid"))
            number = pr.get("number")
            if (pr.get("state") != "MERGED" or pr.get("baseRefName") != scores.MAIN_BRANCH
                    or not branch or type(number) is not int or not 0 < number <= 2**31 - 1
                    or not sha):
                continue
            try:
                at = parse_cutoff(pr.get("mergedAt")) if isinstance(pr.get("mergedAt"), str) else None
            except scores.ScoresError:
                continue
            if at is None or at > follow_up:
                continue
            candidates = [job for job in matches.get((origin, branch, sha), ()) if finished[job["id"]] <= at]
            if len({job["task_id"] for job in candidates}) == 1:
                job = max(candidates, key=lambda j: (j["ts"], j["id"]))
                evidence[job["task_id"]].append({"source": "merged_pr_head", "job_id": job["id"],
                                                 "pr": number, "sha": sha, "ts": at, "merged_at": at})
    return {task: min(rows, key=lambda row: (row["merged_at"] is None, row["ts"], row["job_id"]))
            for task, rows in evidence.items()}


def _linked_task(job, jobs):
    task, links = job["task_id"], job["links"]
    if links is None:
        return task, None
    if not links or job["invalid"] or job["invalid_task"] or not job["head"] or job["head"] != job["base"]:
        return None, "conflicting_review_links"
    for link in links:
        target = jobs.get(link)
        if not target or target["mode"] != "implementation":
            return None, "unresolved_review_links"
        if (target["invalid"] or target["invalid_task"] or target["ts"] > job["ts"]
                or target["head"] != job["head"]
                or (target["repo"] not in (None, "unknown") and job["repo"] not in (None, "unknown")
                    and target["repo"] != job["repo"])
                or (task and target["task_id"] and task != target["task_id"])):
            return None, "conflicting_review_links"
        if not target["task_id"]:
            return None, "unresolved_review_links"
        task = target["task_id"]
    return task, None


def report(root: Path, *, start, until, follow_up, repo=None, records=(), pr_observations=None, lookup_prs=None):
    meta, logs = Budget(META_BUDGET), Budget(LOG_BUDGET)
    coverage = dict.fromkeys(("unreadable_job_dirs", "invalid_job_receipts", "skipped_job_dirs",
                              "council_job_dirs_excluded", "jobs_with_unknown_repo",
                              "conflicting_review_links", "unresolved_review_links"), 0)
    coverage["directory_limit_reached"] = False
    coverage["jobs_root_available"] = True
    unassigned, outside, cohort_usage, merged_usage = (Usage.empty() for _ in range(4))
    cohort, finished, scoped = {}, {}, []
    observations = dict(pr_observations or {})
    try:
        with _dir(root) as root_fd:
            jobs = _scan(root_fd, follow_up, meta, coverage)
            first = {}
            wanted = scores._short_repo(repo)
            for job in sorted(jobs.values(), key=lambda j: (j["ts"], j["id"])):
                ts = job["ts"]
                if wanted:
                    if job["repo"] in (None, "unknown"):
                        coverage["jobs_with_unknown_repo"] += int(ts >= start)
                        continue
                    if scores._short_repo(job["repo"]) != wanted:
                        continue
                task, link_gap = _linked_task(job, jobs)
                if task:
                    first.setdefault(task, ts)
                if ts < start:
                    continue
                if link_gap:
                    coverage[link_gap] += 1
                if task and start <= first[task] < until:
                    cohort.setdefault(task, {"start": first[task], "usage": Usage.empty(), "job_ids": []})
                scoped.append((job, task))
            # Spend limited stdout budget on the requested cohort before overhead.
            for job, task in sorted(scoped, key=lambda pair: pair[1] not in cohort):
                usage, ended = _job_usage(root_fd, job, follow_up, meta, logs)
                if ended is not None:
                    finished[job["id"]] = ended
                if task in cohort:
                    cohort[task]["usage"].add(usage)
                    cohort[task]["job_ids"].append(job["id"])
                elif task:
                    outside.add(usage)
                else:
                    unassigned.add(usage)
    except OSError:
        coverage["jobs_root_available"] = False
    coverage["metadata_budget_exhausted"] = meta.exhausted
    coverage["stdout_budget_exhausted"] = logs.exhausted
    coverage["jobs_without_terminal_at_cutoff"] = len(scoped) - len(finished)
    eligible = _merge_eligible((job for job, _ in scoped), finished)
    coverage["pr_lookup"] = "not_requested"
    if lookup_prs is not None:
        workdirs = {job["workdir"] for job in eligible.values() if job["branch"] and job["workdir"]}
        for workdir in sorted(workdirs - observations.keys()):
            if (observation := lookup_prs(workdir)) is not None:
                observations[workdir] = observation
        coverage["pr_workdirs_unobserved"] = len(workdirs - observations.keys())
        coverage["pr_jobs_without_workdir_or_branch"] = sum(not (j["workdir"] and j["branch"]) for j in eligible.values())
        observations = {path: observations[path] for path in workdirs & observations.keys()}
        gaps = coverage["pr_workdirs_unobserved"] or coverage["pr_jobs_without_workdir_or_branch"]
        coverage["pr_lookup"] = ("partial" if gaps else "ok") if observations else ("failed" if gaps else "off")
    coverage["pr_workdirs"] = len(observations)
    marks = _verified_merges(eligible, finished, records, observations, follow_up)
    tasks, latencies = [], []
    merged = 0
    for task, item in sorted(cohort.items()):
        mark = marks.get(task)
        cohort_usage.add(item["usage"])
        latency = None
        if mark is not None:
            merged += 1
            merged_usage.add(item["usage"])
            if mark["merged_at"] is not None:
                latency = mark["merged_at"] - item["start"]
                latencies.append(latency)
        tasks.append({"task_id": task, "started_at": item["start"], "acceptance": None,
                      "time_to_acceptance_s": None, "verified_merge": mark, "time_to_merge_s": latency,
                      "job_ids": item["job_ids"], "usage": item["usage"].data()})
    incomplete = sum(row["usage"]["complete_attempts"] != row["usage"]["attempts"] for row in tasks)
    merged_data = merged_usage.data()
    observed = merged_data["measured"]["total"]
    per_merge = observed / merged if observed is not None and merged else None
    complete = (merged_data["complete_attempts"] == merged_data["attempts"] and
                not any(coverage[key] for key in ("metadata_budget_exhausted", "directory_limit_reached",
                                                  "unreadable_job_dirs", "invalid_job_receipts",
                                                  "jobs_with_unknown_repo", "conflicting_review_links",
                                                  "unresolved_review_links")))
    return {"scope": "retained_attributed_hw_run_jobs_only", "acceptance_coverage": "unavailable",
            "acceptance_unavailable_reason": "no_task_acceptance_source",
            "intake_start": start, "intake_until": until, "follow_up_until": follow_up,
            "started": len(tasks), "accepted": None, "open_or_unknown": None,
            "accepted_over_started": None, "accepted_per_observation_day": None,
            "observed_tokens_per_accepted_task": None, "usage_per_accepted_task": None,
            "accepted_usage": None, "median_time_to_acceptance_s": None, "time_to_acceptance_samples": 0,
            "verified_merges": {"scope": "exact_sha_in_main_merge_evidence_only", "merged_tasks": merged,
                                "usage": merged_data, "observed_tokens_per_verified_merge": per_merge,
                                "usage_per_verified_merge": per_merge if complete else None,
                                "median_time_to_merge_s": median(latencies) if latencies else None,
                                "time_to_merge_samples": len(latencies)},
            "incomplete_usage_tasks": incomplete, "cohort_usage": cohort_usage.data(),
            "unassigned": unassigned.data(), "outside_cohort": outside.data(), "coverage": coverage, "tasks": tasks}


def render(data):
    def show(value):
        return "неизвестно" if value is None else f"{value:,.2f}".rstrip("0").rstrip(".")

    def components(usage):
        return ", ".join(f"{field}: {show(usage['measured'][field])}" for field in FIELDS)

    def time_at(ts):
        return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")

    coverage = data["coverage"]
    lines = ["## Расход по задачам (эксперимент, только сохранившиеся задания hw-run)",
             (f"Набор: {time_at(data['intake_start'])} — {time_at(data['intake_until'])}; "
              f"учёт до {time_at(data['follow_up_until'])}.")]
    if not coverage["jobs_root_available"]:
        return "\n".join([*lines, "Каталог заданий недоступен: расход и проверенные слияния не рассчитаны."])
    if coverage.get("pr_workdirs_unobserved") or coverage.get("pr_jobs_without_workdir_or_branch"):
        lines.append(f"Не проверены PR: копий без данных — {coverage['pr_workdirs_unobserved']}; "
                     f"заданий без копии или ветки — {coverage['pr_jobs_without_workdir_or_branch']}.")
    merge, cohort, unassigned = data["verified_merges"], data["cohort_usage"], data["unassigned"]
    return "\n".join([
        *lines,
        ("Приёмка задач: неизвестно. Нет источника, подтверждающего приёмку конкретной задачи. "
         "Время и расход на принятую задачу также неизвестны."),
        (f"Задач в наборе: {data['started']}; измеренные компоненты: {components(cohort)}. "
         f"Задач с неполным расходом: {data['incomplete_usage_tasks']}; "
         f"оценка выхода отдельно: {show(cohort['estimated_output'])}."),
        (f"Задач с проверенным слиянием в main: {merge['merged_tasks']} (по точному SHA, не приёмка). "
         f"Медиана до слияния: {show(merge['median_time_to_merge_s'])} с (n={merge['time_to_merge_samples']})."),
        (f"Наблюдаемые токены на задачу с проверенным слиянием: {show(merge['observed_tokens_per_verified_merge'])}; "
         f"при полном покрытии привязанных попыток: {show(merge['usage_per_verified_merge'])}."),
        (f"Без привязки: {unassigned['jobs']} заданий; {components(unassigned)}; "
         f"оценка выхода отдельно: {show(unassigned['estimated_output'])}. "
         f"Известные задачи вне набора: {data['outside_cohort']['jobs']} заданий."),
        ("Отсутствие подтверждения не означает, что слияния не было. Расход координаторов, Courier и прямых CLI "
         "не учтён. Разбивка по задачам и пропускам: --json."),
    ])
