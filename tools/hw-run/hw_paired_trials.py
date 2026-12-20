"""Run a bounded fixture study from the existing duties registry."""

import argparse
import fcntl
import hashlib
import json
import os
import random
import re
import stat
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import hw_feedback_eval
import hw_paired_trials_grade as grade
from hw_duties import collection_night

MODEL = "gpt-6-luna"
SETTINGS = (
    "-s", "workspace-write",
    "-m", MODEL, "-c", 'model_reasoning_effort="medium"',
    "-c", "sandbox_workspace_write.network_access=false",
    "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
    "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
    "--ephemeral", "--json",
)
LOCAL_TOOLS = ("--disable", "apps", "--disable", "multi_agent", "--disable", "in_app_browser",
               "-c", 'web_search="disabled"')
SEED = 20261211
PER_DUTY = 2
MAX_STUDIES = 8
DUTY_SECONDS = 500
PARIS = ZoneInfo("Europe/Paris")
STATUS = {
    "history_full": f"history limit reached ({MAX_STUDIES} studies); earlier evidence preserved",
    "stale": "study state differs from the current configuration",
    "unavailable": "runner, prerequisites or state unavailable",
    "waiting": "outside the fixture collection window",
    "running": "collection incomplete",
    "complete": "all planned trials attempted",
}


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def fingerprint(version, isolation=LOCAL_TOOLS):
    return digest(encode([version, isolation, *(
        digest(path.read_bytes())
        for path in (Path(__file__), Path(grade.__file__), Path(hw_feedback_eval.__file__))
    )]))


def plan():
    rows = [(case, pair, variant) for case in hw_feedback_eval.CASES
            for pair in range(1, 6) for variant in hw_feedback_eval.VARIANTS]
    random.Random(SEED).shuffle(rows)
    return rows


def private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("state directory must be private")


def private_json(path, limit=256 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("untrusted study file")
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("oversized study file")
        return json.loads(raw, object_pairs_hook=hw_feedback_eval._unique_fields)


def write_json(path, record):
    fd, temp = tempfile.mkstemp(prefix=".paired-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encode(record) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if os.path.lexists(temp):
            os.unlink(temp)


def runner_version():
    result = subprocess.run(["codex", "--version"], capture_output=True, check=True, timeout=10)
    version = result.stdout.decode().strip()
    if not re.fullmatch(r"codex-cli [0-9][0-9.a-z+-]{0,40}", version):
        raise ValueError("unrecognized runner")
    return version


def enabled_servers(settings=(), cwd=None):
    result = subprocess.run(["codex", *settings, "mcp", "list", "--json"], cwd=cwd,
                            capture_output=True, check=True, timeout=10)
    entries = json.loads(result.stdout)
    if not isinstance(entries, list) or len(entries) > 128:
        raise ValueError("unrecognized MCP inventory")
    names = []
    for entry in entries:
        name, enabled = entry["name"], entry["enabled"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) or type(enabled) is not bool:
            raise ValueError("unrecognized MCP server")
        if enabled:
            names.append(name)
    return sorted(names)


def isolate_connections():
    return LOCAL_TOOLS + tuple(
        arg for name in enabled_servers() for arg in ("-c", f"mcp_servers.{name}.enabled=false")
    )


def temporary_root():
    tmpdir = os.environ.get("TMPDIR")
    if not tmpdir or not Path(tmpdir).is_absolute() or not Path(tmpdir).is_dir():
        raise ValueError("task temporary root unavailable")
    return tmpdir


def check_prerequisites():
    temporary_root()
    grade.check_sandbox()


def fixture_digest(files):
    return digest(encode({name: digest(raw) for name, raw in files.items()}))


def collect_trial(case, pair, variant, version, isolation):
    files = grade.fixture_files(case, pair)
    fixture_hash = fixture_digest(files)
    prompt = grade.prompt(case)
    policy = grade.policy(case, variant)
    with tempfile.TemporaryDirectory(prefix="hw-paired-", dir=temporary_root()) as tmp:
        fixture = Path(tmp) / "fixture"
        fixture.mkdir(mode=0o700)
        policy_path = fixture / "AGENTS.md"
        policy_path.write_bytes(policy)
        original = policy_path.lstat()
        for name, raw in files.items():
            (fixture / name).write_bytes(raw)
        subprocess.run(["git", "init", "-q", str(fixture)],
                       check=True, capture_output=True, timeout=10)
        if enabled_servers(isolation, cwd=fixture):
            raise ValueError("live service tools remain enabled in fixture")
        command = [
            "hw-permit", "run", "--kind", "lane", "--timeout", "45", "--max-runtime", "100", "--",
            "codex", *isolation, "exec", "-C", str(fixture), *SETTINGS, "-",
        ]
        observed = grade.observe(command, prompt, fixture, files, case)
        current = policy_path.lstat()
        if (observed is None or (current.st_ino, current.st_ctime_ns) != (original.st_ino, original.st_ctime_ns)
                or grade.read_bytes(policy_path) != policy):
            return None
        run, evidence = observed
    hw_feedback_eval._grade(case, evidence)
    return {
        "row": {"case": case, "pair": pair, "variant": variant, "run": digest(run.encode()),
                "model": MODEL, "harness": version, "evidence": evidence},
        "fixture_sha256": fixture_hash,
        "config_sha256": digest(encode([version, isolation, SETTINGS])),
        "prompt_sha256": digest(prompt),
        "policy_sha256": digest(policy),
    }


def _collect(root, study, version, isolation, collect):
    snapshot = root / "study.json"
    schedule = plan()
    try:
        state = private_json(snapshot)
    except FileNotFoundError:
        state = {"study": study, "schedule": list(map(list, schedule)), "version": version,
                 "config_sha256": digest(encode([version, isolation, SETTINGS])), "attempts": []}
    attempts = state["attempts"]
    if (state["study"] != study or state["version"] != version
            or state["schedule"] != list(map(list, schedule))
            or state["config_sha256"] != digest(encode([version, isolation, SETTINGS]))
            or not isinstance(attempts, list) or len(attempts) > len(schedule)):
        return "stale"
    for case, pair, variant in schedule[len(attempts): len(attempts) + PER_DUTY]:
        # A crash or interrupted permit is a missing sample and is never dispatched twice.
        attempts.append(None)
        write_json(snapshot, state)
        try:
            attempt = collect(case, pair, variant, version, isolation)
            if attempt is not None and any(
                prior is not None and prior["row"]["run"] == attempt["row"]["run"]
                for prior in attempts
            ):
                continue
        except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError, IndexError, RecursionError):
            continue
        attempts[-1] = attempt
        write_json(snapshot, state)
    return "complete" if len(attempts) == len(schedule) else "running"


def run(root, now, *, collect=collect_trial, version_probe=runner_version,
        preflight=check_prerequisites, isolation_probe=isolate_connections):
    private_dir(root)
    directory = root / "paired-trials"
    private_dir(directory)
    fd = os.open(directory / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb") as lock:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("untrusted study lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        study = None
        if collection_night(now.timestamp(), DUTY_SECONDS) is None:
            status = "waiting"
        else:
            try:
                version = version_probe()
                isolation = isolation_probe()
                study = fingerprint(version, isolation)
                study_path = directory / study
                if not study_path.exists() and sum(p.is_dir() for p in directory.iterdir()) >= MAX_STUDIES:
                    write_json(directory / "status.json", {"status": "history_full", "study": None})
                    return "history_full"
                preflight()
                private_dir(study_path)
                write_json(directory / "status.json", {"status": "running", "study": study})
                status = _collect(study_path, study, version, isolation, collect)
            except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError, RecursionError):
                status = "unavailable"
        write_json(directory / "status.json", {"status": status, "study": study})
        return status


def verified_rows(state, study):
    schedule = plan()
    attempts = state["attempts"]
    if (state["study"] != study or state["schedule"] != list(map(list, schedule))
            or not isinstance(attempts, list) or len(attempts) > len(schedule)):
        raise ValueError("invalid study coverage")
    for (case, pair, variant), attempt in zip(schedule, attempts):
        if attempt is None:
            continue
        row = attempt["row"]
        if ((row["case"], row["pair"], row["variant"]) != (case, pair, variant)
                or row["model"] != MODEL or row["harness"] != state["version"]
                or attempt["config_sha256"] != state["config_sha256"]
                or attempt["prompt_sha256"] != digest(grade.prompt(case))
                or attempt["policy_sha256"] != digest(grade.policy(case, variant))
                or attempt["fixture_sha256"] != fixture_digest(grade.fixture_files(case, pair))):
            raise ValueError("inconsistent trial inputs")
        yield row


def report(root):
    directory = root / "paired-trials"
    try:
        receipt = private_json(directory / "status.json", limit=1024)
        lines = [f"- Paired trials: {STATUS[receipt['status']]}."]
        study = receipt["study"]
        if study is None:
            return lines
        if not re.fullmatch(r"[a-f0-9]{64}", study):
            raise ValueError("invalid study ID")
        study_dir = directory / study
        try:
            directory_info = study_dir.lstat()
            if not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_mode & 0o077:
                raise ValueError("untrusted study directory")
            state = private_json(study_dir / "study.json")
        except FileNotFoundError:
            return lines
        if "config_sha256" not in state:
            return ["- Paired trials: missing input digests (possibly earlier format). Results excluded."]
        attempts = state["attempts"]
        rows = list(verified_rows(state, study))
        total = len(plan())
        lines.append(f"- Paired trial coverage: {len(rows)}/{total} observations, "
                     f"{len(attempts) - len(rows)} missing after attempt.")
        lines.extend(hw_feedback_eval._summarize(rows))
        return lines
    except FileNotFoundError:
        return ["- Paired trials: no duty receipt."]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return ["- Paired trials: invalid or unreadable duty receipt."]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fingerprint", action="store_true")
    args = parser.parse_args()
    if args.fingerprint:
        print(fingerprint(runner_version(), isolate_connections()))
        return 0
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    try:
        status = run(base / "hw-run" / "night", datetime.now(PARIS))
    except (OSError, ValueError, RecursionError):
        print("Paired trials state unavailable.", file=sys.stderr)
        return 1
    return int(status not in {"running", "complete"})


if __name__ == "__main__":
    raise SystemExit(main())
