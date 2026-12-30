"""Private per-attempt pytest journal. Never infer a pass from absence or from exit 124."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import platform
import re
import sys
from pathlib import Path

import pytest


def digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def identity(shard):
    """Only share results inside one dispatch. Re-collect and bind to the exact ordered plan too."""
    keys = (
        "GITHUB_REPOSITORY_ID",
        "GITHUB_RUN_ID",
        "GITHUB_SHA",
        "GITHUB_WORKFLOW_REF",
        "RUNNER_OS",
        "RUNNER_ARCH",
        "HW_PROGRESS_POOL",
    )
    values = [os.environ.get(k) for k in keys]
    if not all(values) or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        return None
    packages = sorted(
        (p.name or "", p.version or "") for p in importlib.metadata.distributions()
    )
    return digest(
        ["night-v1", values, shard, sys.version, platform.platform(), packages]
    )


def failure_notice(report):
    """Emit the first failure immediately, even if a later timeout cuts off pytest's summary."""
    location = "unknown"
    origin = getattr(report, "location", None)
    if isinstance(origin, (tuple, list)) and len(origin) >= 2:
        path, line = origin[:2]
        if (isinstance(path, str) and len(path) <= 256
                and re.fullmatch(r"(?:[a-zA-Z0-9_-]+/)*test_[a-zA-Z0-9_]+[.]py", path)
                and type(line) is int and 0 <= line < 10**7):
            location = f"{path}:{line + 1}"
    phase = report.when if report.when in ("setup", "call", "teardown") else "unknown"
    return (f"::error::Night check failed. location={location} phase={phase} "
            f"case_sha256={digest(report.nodeid)}. Independent checks continue.")


class Progress:
    """Only committed, complete passes are reusable. All other outcomes run normally."""

    def __init__(self, context, prior, journal):
        self.context = context
        self.prior, self.journal = Path(prior), Path(journal)
        self.stream = None
        self.phases = {}
        self.failed = False

    def _restore(self, plan):
        if not self.prior.exists():
            if os.environ.get("GITHUB_RUN_ATTEMPT", "1") != "1":
                print(
                    "No checkpoint for this retry. Running the complete shard.",
                    file=sys.stderr,
                )
            return set()
        try:
            if self.prior.is_symlink() or self.prior.stat().st_size > 150 * (
                len(plan) + 1
            ):
                raise ValueError
            # A torn last line is not a committed result.
            lines = self.prior.read_bytes().split(b"\n")[:-1]
            if not lines or lines[0].decode("ascii") != self.header:
                raise ValueError
            saved = set()
            for line in lines[1:]:
                case, checksum = line.decode("ascii").split(" ")
                if (
                    case not in plan
                    or case in saved
                    or checksum != digest([self.header, case])
                ):
                    raise ValueError
                saved.add(case)
            # Refuse to turn an empty retry into a passing run.
            if saved == plan:
                raise ValueError
            return saved
        except (OSError, ValueError):
            print("Unusable checkpoint. Running the complete shard.", file=sys.stderr)
            return set()

    def _write(self, data):
        if self.stream is not None:
            try:
                if self.stream.write(data + b"\n") != len(data) + 1:
                    raise OSError("short journal write")
            except OSError:
                # A valid prefix without a later FAILED marker could otherwise hide
                # a red test behind a subsequent execution timeout. Neither
                # truncation nor removal needs another journal record.
                try:
                    os.ftruncate(self.stream.fileno(), 0)
                except OSError:
                    try:
                        self.journal.unlink(missing_ok=True)
                    except OSError:
                        pytest.exit("Cannot invalidate failed checkpoint", returncode=1)
                self.stream.close()
                self.stream = None
                print("Checkpoint unavailable. Tests continue.", file=sys.stderr)

    def _commit(self, case):
        self._write(f"{case} {digest([self.header, case])}".encode())

    @pytest.hookimpl(trylast=True)
    def pytest_collection_finish(self, session):
        ordered = [digest(i.nodeid) for i in session.items]
        plan = set(ordered)
        if not plan or len(plan) != len(ordered) or session.testsfailed:
            return
        self.header = digest([self.context, ordered])
        saved = self._restore(plan)
        try:
            self.stream = self.journal.open("xb", buffering=0)
        except OSError:
            print("No private journal. Running the complete shard.", file=sys.stderr)
            return
        self._write(self.header.encode())
        for case in sorted(saved):
            self._commit(case)
        if saved:
            omitted = [i for i in session.items if digest(i.nodeid) in saved]
            session.items[:] = [
                i for i in session.items if digest(i.nodeid) not in saved
            ]
            session.config.hook.pytest_deselected(items=omitted)
        print(
            f"Night progress: plan={len(plan)} restored={len(saved)} remaining={len(session.items)}",
            flush=True,
        )

    def pytest_runtest_logreport(self, report):
        phases = self.phases.setdefault(report.nodeid, [])
        phases.append(
            report.when if report.passed and not hasattr(report, "wasxfail") else None
        )
        if report.failed and not self.failed:
            self.failed = True
            # A timeout later in the session must not turn a real failure into a silent retry.
            self._write(b"FAILED")
            # Quiet pytest writes "F" without a newline. A workflow command must start a line.
            print("\n" + failure_notice(report), flush=True)

    def pytest_runtest_logfinish(self, nodeid, location):
        phases = self.phases.pop(nodeid, None)
        if self.stream is not None and phases == [
            "setup",
            "call",
            "teardown",
        ]:
            self._commit(digest(nodeid))

    def pytest_unconfigure(self, config):
        if self.stream is not None:
            self.stream.close()


class Recheck:
    """Bind one diagnostic rerun and one fresh confirmation to a complete first run."""

    def __init__(self, context, mode, evidence):
        self.context, self.mode, self.evidence = context, mode, evidence
        self.header = None
        self.expected, self.finished, self.failures = set(), set(), set()
        self.passed = {}
        self.invalid = False

    @pytest.hookimpl(trylast=True)
    def pytest_collection_finish(self, session):
        plan = [digest(item.nodeid) for item in session.items]
        self.header = digest([self.context, plan])
        self.expected = set(plan)
        if not plan or len(plan) != len(self.expected) or session.testsfailed:
            self.invalid = True
        if self.mode == "part-1":
            return
        if self.invalid or self.header != self.evidence[0] or not self.targets <= self.expected:
            pytest.exit("Night recheck plan changed", returncode=1)
        if self.mode == "isolated":
            session.items[:] = [item for item in session.items if digest(item.nodeid) in self.targets]
            self.expected = self.targets

    @property
    def targets(self):
        return set(self.evidence[1:])

    def pytest_runtest_logreport(self, report):
        case = digest(report.nodeid)
        if report.failed:
            self.failures.add(case)
            if report.when != "call":
                self.invalid = True
        if report.passed and not hasattr(report, "wasxfail"):
            self.passed.setdefault(case, []).append(report.when)

    def pytest_runtest_logfinish(self, nodeid, location):
        case = digest(nodeid)
        if case in self.finished:
            self.invalid = True
        self.finished.add(case)

    def complete(self):
        return bool(self.expected) and not self.invalid and self.finished == self.expected


def run(args, shard, prior, journal):
    context = identity(shard) if journal else None
    mode = Path(journal).name if journal else ""
    if mode in ("isolated", "confirm"):
        path = Path(prior)
        if not context or path.is_symlink() or path.stat().st_size > 65 * 11:
            return 1
        evidence = path.read_text(encoding="ascii").splitlines()
        if not 2 <= len(evidence) <= 11 or any(not re.fullmatch("[a-f0-9]{64}", x) for x in evidence):
            return 1
        check = Recheck(context, mode, evidence)
        rc = pytest.main(args, plugins=[check])
        if rc or not check.complete() or check.failures:
            return 1
        return int(any(check.passed.get(case) != ["setup", "call", "teardown"] for case in check.targets))

    plugins = [Progress(context, prior, journal)] if context else []
    if not context or mode != "part-1":
        return pytest.main(args, plugins=plugins)
    check = Recheck(context, mode, [])
    rc = pytest.main(args, plugins=[*plugins, check])
    if rc == 1 and check.complete() and 0 < len(check.failures) <= 10:
        # Never pass node IDs from log output to a command. Only opaque digests
        # of freshly collected cases are used, and only in this private job.
        with Path(journal).with_name("recheck").open("x", encoding="ascii") as out:
            print(check.header, *sorted(check.failures), sep="\n", file=out)
    return rc
