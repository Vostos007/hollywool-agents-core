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


def run(args, shard, prior, journal):
    context = identity(shard) if journal else None
    plugins = [Progress(context, prior, journal)] if context else []
    return pytest.main(args, plugins=plugins)
