#!/usr/bin/env python3
"""One budget-aware CI waiter, using only stdlib and gh."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import pwd
import re
import statistics
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

FAIL_LINE = re.compile(r"FAILED |ERROR |Error:|[0-9]+ failed|AssertionError|Traceback")
RUN_FIELDS = "databaseId,workflowName,name,status,conclusion,createdAt,updatedAt,attempt"


class CiError(Exception):
    pass


class CiUsageError(CiError):
    """Ошибка аргументов командной строки: main печатает причину, а не только имя класса."""


# --- Общая доля запросов GitHub на час (наряд load-plan, п.3) --------------------
#
# Счётчик общий для всех ожидателей хоста: файл состояния под flock, как у
# hw_permit. Каждый запрос gh (включая api rate_limit) берёт единицу; при
# исчерпании доли ожидатель спит до границы следующего часового окна. Доля
# настраивается HW_CI_GH_BUDGET (умолчание 1500 из 5000 в час на всех вместе).
# Путь состояния: HW_GH_BUDGET_STATE, иначе общий каталог hw-permit.

GH_BUDGET_DEFAULT = 1500


def _host_home() -> Path:
    """Дом учётной записи: общий счётчик виден всем ожидателям хоста."""
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        return Path.home()


def gh_budget_share() -> int:
    raw = os.environ.get("HW_CI_GH_BUDGET", "")
    try:
        value = int(raw)
    except ValueError:
        return GH_BUDGET_DEFAULT
    return value if value > 0 else GH_BUDGET_DEFAULT


def gh_budget_path() -> Path:
    env = os.environ.get("HW_GH_BUDGET_STATE")
    if env:
        return Path(env)
    return _host_home() / ".local" / "state" / "hw-permit" / "gh-budget.json"


class GhBudget:
    """Счётчик запросов за часовое окно; один писатель под flock."""

    def __init__(self, path, share, clock, sleeper):
        self.path = Path(path)
        self.lock = self.path.with_suffix(".lock")
        self.share = share
        self.now = clock
        self.sleep = sleeper

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict) or not all(
            type(data.get(key)) is int and data[key] >= 0 for key in ("window", "used")
        ) or data.get("schema") != 1:
            raise ValueError("invalid budget state")
        return data

    def _write(self, state: dict) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def take(self, max_wait: float | None, *, nonblocking_lock: bool = False) -> bool:
        """Взять единицу; при исчерпании спать до сброса окна.

        max_wait — предел ожидания (дедлайн wait-режима); None — не ждать
        вовсе: быстрый отказ для разового status. False — единицы не дали.
        """
        deadline = None if max_wait is None else self.now() + max_wait
        while True:
            problem = False
            reset = None
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.lock.open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking_lock else 0))
                    try:
                        state = self._read()
                    except (OSError, ValueError, UnicodeError):
                        state = None
                    window = int(self.now() // 3600)
                    window = max(window, state.get("window", window) if state else window)
                    reset = (window + 1) * 3600
                    if state is None:
                        state = {"schema": 1, "window": window, "used": self.share,
                                 "unavailable": True}
                        problem = True
                        self._write(state)
                    if state.get("window") != window:
                        state = {"schema": 1, "window": window, "used": 0}
                    state["limit"] = self.share
                    if not state.get("unavailable") and state["used"] < self.share:
                        state["used"] += 1
                        self._write(state)
                        return True
            except OSError:
                problem = True
            if reset is None:
                reset = (int(self.now() // 3600) + 1) * 3600
            if problem:
                print(f"gh budget state unavailable or invalid; wait until {hhmm(reset)}", file=sys.stderr)
            wait = reset - self.now()
            if wait <= 0:
                continue  # окно сменилось, пока держали замок — считаем заново
            if deadline is None:
                if not problem:
                    print(f"gh budget share exhausted until {hhmm(reset)}", file=sys.stderr)
                return False  # разовый отказ без ожидания (status)
            remaining = deadline - self.now()
            if remaining <= 0:
                return False
            if not problem:
                print(f"gh budget share exhausted, sleep until {hhmm(reset)}", file=sys.stderr)
            self.sleep(min(wait, remaining))
            if remaining <= wait:
                return False


_BUDGET = None


def budget() -> GhBudget:
    global _BUDGET
    if _BUDGET is None:
        _BUDGET = GhBudget(gh_budget_path(), gh_budget_share(), now, sleep)
    return _BUDGET


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise CiUsageError(message)


def parse_args(argv):
    parser = Parser(prog="hw-ci")
    parser.add_argument("mode", choices=["wait", "status"])
    parser.add_argument("--repo")
    parser.add_argument("--pr", action="append", type=int, default=[])
    parser.add_argument("--sha", action="append", default=[])
    parser.add_argument("--timeout-min", type=float, default=90)
    parser.add_argument("--out", type=Path, default=Path(os.environ.get("HW_CI_OUT", Path.home() / ".cache/hw-ci")))
    ns = parser.parse_args(argv)
    if not ns.pr and not ns.sha:
        parser.error("at least one --pr or --sha is required")
    if any(p <= 0 for p in ns.pr) or any(not re.fullmatch(r"[0-9a-fA-F]{40}", s) for s in ns.sha):
        parser.error("expected positive PR numbers or full 40-digit commit SHAs")
    if not 0 < ns.timeout_min < float("inf"):
        parser.error("timeout must be positive and finite")
    if ns.repo and not re.fullmatch(r"[\w.-]+/[\w.-]+", ns.repo):
        parser.error("expected OWNER/NAME")
    return ns


def now():
    # A subprocess test clock: no real sleeps and no network in CLI tests.
    if "HW_CI_NOW" in os.environ:
        hook = Path(os.environ["HW_CI_SLEEP_HOOK"])
        elapsed = sum(map(float, hook.read_text().splitlines())) if hook.exists() else 0
        return float(os.environ["HW_CI_NOW"]) + elapsed
    return time.time()


def monotonic():
    return now() if "HW_CI_NOW" in os.environ else time.monotonic()


def sleep(seconds):
    if seconds <= 0:
        return
    hook = os.environ.get("HW_CI_SLEEP_HOOK")
    if hook:
        with Path(hook).open("a") as f:
            f.write(f"{float(seconds)}\n")
    else:
        time.sleep(seconds)


def hhmm(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%H:%M")


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


class Gh:
    def __init__(self, repo):
        self.repo = repo
        self.reset = now() + 3600
        self.deadline = None

    def run(self, args):
        max_wait = None if self.deadline is None else self.deadline - monotonic()
        if not budget().take(max_wait):
            raise CiError("gh budget share exhausted")
        command = ["gh", *args]
        if self.repo and args[0] != "api":
            command += ["--repo", self.repo]
        timeout = 60 if self.deadline is None else min(60, self.deadline - monotonic())
        if timeout <= 0:
            raise CiError("gh deadline reached")
        try:
            result = subprocess.run(command, capture_output=True, text=True, shell=False, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise CiError("gh command timed out") from exc
        if result.returncode:
            # Do not echo arbitrary gh output, which may contain private logs.
            limited = "403" in result.stderr or "rate limit" in result.stderr.lower()
            raise CiError("gh log limited" if limited else "gh command failed")
        return result.stdout

    def json(self, args):
        return json.loads(self.run(args))

    def budget(self, deadline, waiting):
        while True:
            core = self.json(["api", "rate_limit", "--jq", ".resources.core"])
            self.reset = float(core["reset"])
            if int(core["remaining"]) >= 300:
                return True
            wake = self.reset + 30
            if wake <= now():
                wake = now() + 300
            print(f"limit low, sleep until {hhmm(wake)}", file=sys.stderr)
            if not waiting:
                return False
            sleep(max(0, min(wake - now(), deadline - monotonic())))
            if monotonic() >= deadline:
                return False


@dataclass
class Target:
    label: str
    sha: str | None = None
    pr: int | None = None
    runs: dict = field(default_factory=dict)
    next_poll: float = 0
    next_discovery: float = 0
    unchanged: int = 0
    snapshot: tuple = ()

    def done(self):
        return bool(self.runs) and all(state(r) for r in self.runs.values())


def state(row):
    if row["status"].lower() != "completed":
        return None
    conclusion = row["conclusion"]
    if conclusion in ("success", "skipped", "neutral"):
        return "success"
    return conclusion if conclusion in ("cancelled", "timed_out") else "failure"


def snapshot(target):
    return tuple((rid, r["status"], r["conclusion"], r.get("attempt", 1)) for rid, r in target.runs.items())


def expected_delay(gh, workflow, cache):
    if workflow not in cache:
        rows = gh.json(["run", "list", "--workflow", workflow, "--status", "success",
                        "--limit", "10", "--json", "createdAt,updatedAt"])
        durations = [max(0, timestamp(r["updatedAt"]) - timestamp(r["createdAt"])) for r in rows]
        cache[workflow] = max(60, 0.8 * statistics.median(durations)) if durations else 240
    return cache[workflow]


def discover(gh, target, waiting, cache):
    if target.sha is None:
        target.sha = gh.json(["pr", "view", str(target.pr), "--json", "headRefOid"])["headRefOid"]
    rows = gh.json(["run", "list", "--commit", target.sha, "--limit", "100", "--json", RUN_FIELDS])
    initial = not target.runs
    for row in rows:
        rid = int(row["databaseId"])
        if row.get("attempt", 1) >= target.runs.get(rid, {}).get("attempt", 1):
            target.runs[rid] = row
    target.next_discovery = monotonic() + 600
    if not initial:
        return
    target.snapshot = snapshot(target)
    delay = 180
    if waiting and rows and not target.done():
        delay = max(expected_delay(gh, r["workflowName"], cache) for r in rows if not state(r))
    target.next_poll = monotonic() + (delay if rows else 600)


def refresh(gh, target):
    for rid, row in target.runs.items():
        row.update(gh.json(["run", "view", str(rid), "--json",
                            "status,conclusion,name,attempt,createdAt,updatedAt"]))
    current = snapshot(target)
    target.unchanged = target.unchanged + 1 if current == target.snapshot else 0
    target.snapshot = current
    target.next_poll = monotonic() + (300 if target.unchanged >= 3 else 180)


def open_output_dir(out):
    # Anchor every component; path checks alone race with symlink replacement.
    parts = Path(os.path.abspath(out)).parts
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(parts[0], flags)
    try:
        for part in parts[1:]:
            try:
                os.mkdir(part, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        os.fchmod(fd, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def failed_log(gh, rid, out, allow_remote=True):
    content = None
    if allow_remote:
        try:
            content = gh.run(["run", "view", str(rid), "--log-failed"])
        except CiError:
            pass
    if content is None:
        print(f"log unavailable until {hhmm(gh.reset)}", file=sys.stderr)
        return None
    lines = [line for line in content.splitlines() if FAIL_LINE.search(line)][:60]
    path = out / f"{rid}.failed.txt"
    directory = None
    try:
        directory = open_output_dir(out)
        try:
            info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            info = None
        if info:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("not a private regular file")
            os.unlink(path.name, dir_fd=directory)
        # Never truncate a pre-existing inode, even if swapped after stat.
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_EXCL | os.O_NONBLOCK,
                     0o600, dir_fd=directory)
        with os.fdopen(fd, "w") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError("not a regular file")
            os.fchmod(stream.fileno(), 0o600)
            stream.write("\n".join(lines) + ("\n" if lines else ""))
    except OSError:
        print(f"refusing log write for run={rid}: unsafe or unwritable output", file=sys.stderr)
        return None
    finally:
        if directory is not None:
            os.close(directory)
    return path


def summarize(gh, targets, out, timed_out=False):
    failures = 0
    for target in targets:
        if not target.runs:
            print(f"{target.label} workflow timed_out run=- attempt=0 dur=0")
        for rid, row in target.runs.items():
            result = state(row) or "timed_out"
            duration = max(0, int(timestamp(row["updatedAt"]) - timestamp(row["createdAt"])))
            line = (f'{target.label} {row["workflowName"]} {result} run={rid} '
                    f'attempt={row.get("attempt", 1)} dur={duration}')
            if result == "failure":
                path = failed_log(gh, rid, out, allow_remote=not timed_out)
                if path:
                    line += f" log={path}"
            print(line)
            failures += state(row) not in (None, "success")
    if timed_out or not all(t.done() for t in targets):
        print("TIMEOUT")
        return 2
    print(f"FAILED {failures}" if failures else "ALL_GREEN")
    return 1 if failures else 0


def execute(ns):
    gh = Gh(ns.repo)
    targets = ([Target(f"pr={p}", pr=p) for p in dict.fromkeys(ns.pr)] +
               [Target(f"sha={s[:12]}", sha=s) for s in dict.fromkeys(ns.sha)])
    waiting = ns.mode == "wait"
    deadline = monotonic() + ns.timeout_min * 60
    gh.deadline = deadline if waiting else None
    cache = {}
    while True:
        due = [t for t in targets if t.next_poll <= monotonic()]
        try:
            if due:
                if not gh.budget(deadline, waiting):
                    return summarize(gh, targets, ns.out, timed_out=True)
                for target in due:
                    if target.runs:
                        refresh(gh, target)
                        if target.next_discovery <= monotonic():
                            discover(gh, target, waiting, cache)
                    else:
                        discover(gh, target, waiting, cache)
            if not waiting:
                return summarize(gh, targets, ns.out)
            if all(t.done() for t in targets):
                # A verdict is a barrier across every target, not just those due now.
                for target in targets:
                    discover(gh, target, waiting, cache)
                    refresh(gh, target)
                if all(t.done() for t in targets):
                    return summarize(gh, targets, ns.out)
        except CiError:
            if not waiting:
                raise
            print("gh error this pass; retrying until deadline", file=sys.stderr)
            for target in due:
                target.next_poll = monotonic() + 180
        next_poll = min(t.next_poll for t in targets)
        sleep(max(0, min(next_poll, deadline) - monotonic()))
        if monotonic() >= deadline:
            return summarize(gh, targets, ns.out, timed_out=True)


def main(argv=None):
    try:
        return execute(parse_args(argv))
    except CiUsageError as exc:
        print(f"hw-ci error: {exc}", file=sys.stderr)
        return 3
    except (CiError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"hw-ci error: {exc.__class__.__name__}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
