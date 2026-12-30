"""Credit standalone, byte-identical suites on trusted nightly main."""

from __future__ import annotations

import functools
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = "Vostos007/hollywool-agents-core"
SUITES = (
    "tools/memory/tests/test_memclean.py",
    "tools/memory/tests/test_obsarchive.py",
)
MODULES = ("tools/memory/memclean.py", "tools/memory/obsarchive.py")
FIXTURES = "tools/memory/tests/fixtures/memory/"
WORKFLOW = ".github/workflows/preview.yml"


def get(path):
    client = http.client.HTTPSConnection("api.github.com", timeout=5)
    try:
        client.request(
            "GET", f"/repos/{REPO}/{path}", headers={"User-Agent": "nightly-proof"}
        )
        result = client.getresponse()
        if result.status != 200:
            raise ValueError("unavailable proof")
        return json.loads(result.read(1_000_000))
    finally:
        client.close()


def blob(path):
    data = path.read_bytes()
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def _tracked(root):
    """Map every tracked path to its index (mode, blob): git content, fail closed."""
    try:
        listing = subprocess.run(
            ["git", "ls-files", "-s", "-z", "--"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    tracked = {}
    for line in listing.removesuffix("\0").split("\0"):
        meta, _, name = line.partition("\t")
        columns = meta.split()
        if len(columns) != 3 or columns[2] != "0" or not name or name in tracked:
            return None
        tracked[name] = (columns[0], columns[1])
    return tracked


def _split_map(root):
    """Parse every INCLUDE line of the split config; unknown format fails."""
    pairs, directives = [], {}
    try:
        text = (root / ".github/repo-split.conf").read_text()
    except OSError:
        return None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("INCLUDE="):
            spec = line[len("INCLUDE="):]
            private, sep, public = spec.partition(":")
            if not private or (sep and not public) or ":" in public:
                return None
            for path in (private, public or private):
                if any(part in ("", ".", "..") for part in path.split("/")):
                    return None
            if sep and not private.startswith("public/"):
                return None
            pairs.append((private, public or private))
            continue
        key, sep, value = line.partition("=")
        if not sep or key in directives or key not in ("PUBLIC_REPO", "SCHEME", "PREFIX", "ADOPT"):
            return None
        directives[key] = value
    if (
        directives.get("PUBLIC_REPO") != REPO
        or directives.get("SCHEME") != "snapshot"
        or directives.get("PREFIX") != "."
        or len({p for p, _ in pairs}) != len(pairs)
        or len({q for _, q in pairs}) != len(pairs)
    ):
        return None
    return pairs


CHAT = ("tests/test_hw_chat.py",)
WRAPPERS = ("tests/test_hw_run_classify.py", "tests/test_hw_run_state.py")
COURIERS = "tools/hw-run/wrap/couriers.json"
WRAPPER_INPUTS = (
    COURIERS,
    "tools/hw-run/wrap/hw_run_stop.py",
    "tools/hw-run/wrap/horcachat_defaults.json",
    "tools/claude-plugins/hw-run/scripts/hw_run_job_stop.py",
    "tools/claude-plugins/hw-run/scripts/hw_run_classify.py",
    "tools/claude-plugins/hw-run/scripts/hw_run_state.py",
    "tools/hw-run/wrap/hw_run_adoption.py",
    "tools/hw-run/wrap/hw_run_view.py",
    "tools/hw-run/wrap/hw_run_state.py",
    "tools/hw-run/wrap/hw_run_classify.py",
)
# The CLI suite, the World fixture it imports, the launchers it runs and their
# direct module imports. Each must be exported under its own path.
CLI_SUITES = ("tools/tests/test_hw_review_cli.py",)
CLI_REQUIRED = (
    "bin/hw-merge",
    "bin/hw-review",
    "bin/hw-run",
    "tools/hw_merge.py",
    "tools/hw_review.py",
    "tools/hw_review_runtime.py",
    "tools/hw-run/hw_run.py",
    "tools/tests/test_hw_review.py",
    "tools/tests/test_hw_review_cli.py",
)
# Directories whose local file names must equal the exported names exactly,
# so a private-only module cannot change what these suites import.
CLI_DIRS = ("bin", "tools", "tools/hw-run")
CLI_TEST_DIR = "tools/tests"
# Reviewed private-only test sibling; imported by no exported module.
CLI_TEST_PRIVATE = ("tools/tests/test_decision_board_browser.py",)
# Both reviewed workflows run all suites on push. Only the newer schedule may reuse a push.
FULL_WORKFLOW = "70c46b1f38c710228c50080ce5c72d58ff5b79d2"


LEGACY_REUSE_WORKFLOW = "e2e322fa5657afc6ca52ba467d243f68ca1bac04"
REUSE_WORKFLOW = "8d36279357d66c98818503ed3dc2a90f57af1b64"
MATRIX_WORKFLOWS = (REUSE_WORKFLOW,)
MATRIX_SHARD_JOBS = frozenset(f"shard ({i})" for i in range(6))
REUSE_WORKFLOWS = (
    "d20f6210b2398d9751924ee0fd17f027f015e013",
    "160c289fb6b7e16c5d602638d1d84c7fd38522ab",
    LEGACY_REUSE_WORKFLOW,
    REUSE_WORKFLOW,
)

# Separate reviewed pins because sibling fixtures differ in the public snapshot.
LOCAL_CONFIGS = {
    # The reviewed isolation fixture returns before changing non-HH tests.
    "tests/conftest.py": "c2de93e17b74e126411a5a9b4615d6e3491c2dbe",
    "install/tests/conftest.py": "756dc496feff695f52c17d70dc58d6b5ab47a3af",
}
COMPAT_SIBLING_HOSTED = {
    "orchestration/tests/conftest.py": ("f4277d3717aad67576bcfb3b4762b5c91a066932",),
}
SIBLINGS = {
    "orchestration/tests/conftest.py": (
        "0a8752ddb99972175216b1cd2ce1badd3106f9dc",
        "0a8752ddb99972175216b1cd2ce1badd3106f9dc",
    ),
    "tools/hw-run/tests/conftest.py": (
        "9fa3f0469feb2f217ddc366b091d9213cc2bb604",
        "9fa3f0469feb2f217ddc366b091d9213cc2bb604",
    ),
}


def _executed(fetch, lock, run_id, event):
    sha, tree = lock["commit"], lock["tree"]
    run = fetch(f"actions/runs/{run_id}")
    if not (
        run["id"] == run_id
        and run["repository"]["id"] == 1498371695
        and run["repository"]["full_name"] == REPO
        and run["event"] == event
        and run["head_branch"] == "main"
        and run["head_sha"] == sha
        and run["head_commit"]["tree_id"] == tree
        and run["path"] == WORKFLOW
        and run["status"] == "completed"
        and run["conclusion"] == "success"
        and run["run_attempt"] == 1
    ):
        return False
    age = datetime.now(timezone.utc) - datetime.fromisoformat(
        run["run_started_at"].replace("Z", "+00:00")
    )
    if not timedelta(0) <= age < timedelta(hours=24):
        return False
    jobs = fetch(f"actions/runs/{run_id}/attempts/1/jobs")
    if lock["workflow_blob"] in MATRIX_WORKFLOWS:
        job_list = jobs["jobs"]
        if jobs["total_count"] != len(job_list):
            return False
        by_name = {j["name"]: j for j in job_list}
        if len(by_name) != len(job_list):
            return False
        if event == "push":
            expected_names = MATRIX_SHARD_JOBS | {"preview-result"}
            if set(by_name) != expected_names:
                return False
            for name, j in by_name.items():
                if not (
                    j["head_sha"] == sha
                    and j["run_id"] == run_id
                    and j["conclusion"] == "success"
                ):
                    return False
                step_name = (
                    "Verify matrix shards"
                    if name == "preview-result"
                    else "Test exported Python shard"
                )
                if [
                    s["conclusion"] for s in j["steps"] if s["name"] == step_name
                ] != ["success"]:
                    return False
            return True
        if event == "schedule":
            job = by_name.get("preview-result")
            if not job or not (
                job["head_sha"] == sha
                and job["run_id"] == run_id
                and job["conclusion"] == "success"
            ):
                return False
            for name, j in by_name.items():
                if name == "preview-result":
                    continue
                if not (
                    j["head_sha"] == sha
                    and j["run_id"] == run_id
                    and j["conclusion"] == "skipped"
                ):
                    return False
            steps = [
                s["conclusion"]
                for s in job["steps"]
                if s["name"] == "Test every exported Python suite"
            ]
            if steps == ["success"]:
                return True
            if (
                steps == ["skipped"]
                and [
                    s["conclusion"]
                    for s in job["steps"]
                    if s["name"] == "Check recent full push"
                ]
                == ["success"]
            ):
                return _executed(fetch, lock, lock["run"], "push")
        return False

    if jobs["total_count"] != 1 or len(jobs["jobs"]) != 1:
        return False
    job = jobs["jobs"][0]
    if not (
        job["head_sha"] == sha
        and job["run_id"] == run_id
        and job["name"] == "preview-result"
        and job["conclusion"] == "success"
    ):
        return False
    steps = [
        s["conclusion"]
        for s in job["steps"]
        if s["name"] == "Test every exported Python suite"
    ]
    if steps == ["success"]:
        return True
    if (
        event == "schedule"
        and lock["workflow_blob"] in REUSE_WORKFLOWS
        and steps == ["skipped"]
        and [
            s["conclusion"]
            for s in job["steps"]
            if s["name"] == "Check recent full push"
        ]
        == ["success"]
    ):
        # The skipped step proves nothing. Verify the pinned push independently.
        return _executed(fetch, lock, lock["run"], "push")
    return False


def _matching_fixture(root, name, entries, workflow):
    """Only credit an explicitly exported, reviewed fixture in the matrix."""
    if workflow != REUSE_WORKFLOW or len(entries) != 1:
        return False
    entry = entries[0]
    pin = LOCAL_CONFIGS[name]
    if (entry["type"], entry["mode"], entry["sha"]) != ("blob", "100644", pin):
        return False
    path = root / name
    config = root / ".github/repo-split.conf"
    tracked = _tracked(root) or {}
    return bool(
        config.resolve() == config and config.is_file()
        and tracked.get(".github/repo-split.conf") == ("100644", blob(config))
        and (name, name) in (_split_map(root) or ())
        and tracked.get(name) == ("100644", pin)
        and path.resolve() == path and path.is_file()
        and not path.stat().st_mode & 0o111 and blob(path) == pin
    )


def verified(root, fetch=get, *, wrappers=False, chat=False, cli=False,
             capture=None, pinned=None):
    if chat and not wrappers:
        return False
    if cli and (wrappers or chat):
        return False
    if pinned is not None:
        # Only the trusted window job can provide the initial main observation.
        # Re-read the run, all jobs and the exact local/exported tree below.
        if (not cli or capture is not None or not isinstance(pinned, dict)
                or pinned.get("workflow_blob") != REUSE_WORKFLOW
                or not re.fullmatch("[0-9a-f]{40}", pinned.get("commit", ""))):
            return False
        lock = pinned
        latest = fetch("actions/workflows/preview.yml/runs?branch=main&event=push"
                       f"&head_sha={lock['commit']}&per_page=1")
        pushes = latest["workflow_runs"]
        if (latest["total_count"] < 1 or not isinstance(pushes, list) or len(pushes) != 1
                or pushes[0]["head_sha"] != lock["commit"] or pushes[0]["id"] != lock["run"]):
            return False
    elif cli:
        # The static memory package lock is independent of the current export.
        head = fetch("branches/main")
        latest = fetch("actions/workflows/preview.yml/runs?branch=main&event=push&per_page=1")
        pushes = latest["workflow_runs"]
        if (
            head.get("name") != "main"
            or latest["total_count"] < 1
            or not isinstance(pushes, list)
            or len(pushes) != 1
            or pushes[0]["head_sha"] != head["commit"]["sha"]
        ):
            return False
        lock = {
            "commit": head["commit"]["sha"],
            "tree": head["commit"]["commit"]["tree"]["sha"],
            "run": pushes[0]["id"],
            "workflow_blob": REUSE_WORKFLOW,
        }
    else:
        lock = json.loads((root / "public.lock").read_text())
    sha, tree, run_id = lock["commit"], lock["tree"], lock["run"]
    if (
        not all(re.fullmatch("[0-9a-f]{40}", x) for x in (sha, tree))
        or type(run_id) is not int
        or run_id <= 0
    ):
        return False
    # Only the newest scheduled run for the reviewed public revision can
    # supersede its initial push. A failed refresh keeps this package local.
    runs = []
    if not cli and not wrappers:
        recent = fetch(
            f"actions/workflows/preview.yml/runs?branch=main&event=schedule&head_sha={sha}&per_page=1"
        )
        runs = recent["workflow_runs"]
        if not isinstance(runs, list) or len(runs) != min(1, recent["total_count"]):
            return False
    event = "push"
    if runs:
        event = "schedule"
        run_id = runs[0]["id"]
        if type(run_id) is not int or run_id <= 0:
            return False
    if not _executed(fetch, lock, run_id, event):
        return False
    listing = fetch(f"git/trees/{tree}?recursive=1")
    if listing["truncated"] is not False or listing["sha"] != tree:
        return False
    public = {p["path"]: p for p in listing["tree"] if p["type"] == "blob"}
    if public[WORKFLOW]["sha"] != lock["workflow_blob"]:
        return False
    if wrappers and lock["workflow_blob"] not in (FULL_WORKFLOW, *REUSE_WORKFLOWS):
        return False
    directories = (
        ("", "tests/")
        if wrappers
        else ("", "tools/", "tools/tests/")
        if cli
        else ("", "tools/", "tools/memory/", "tools/memory/tests/")
    )
    for directory in directories:
        for config in (
            "conftest.py",
            "pytest.ini",
            "setup.cfg",
            "tox.ini",
            "pyproject.toml",
        ):
            path = root / (directory + config)
            name = directory + config
            if name == "tests/conftest.py" and name in LOCAL_CONFIGS:
                entries = [e for e in listing["tree"] if e["path"] == name]
                if entries and not _matching_fixture(root, name, entries, lock["workflow_blob"]):
                    return False
                continue
            if path.exists() or path.is_symlink() or name in public:
                return False
    if cli:
        # The public snapshot must be exactly the mapped export of this tree:
        # every mapped file tracked and byte-identical locally, nothing extra,
        # nothing missing, no symlinks, no unknown mapping syntax.
        pairs = _split_map(root)
        if not pairs:
            return False
        mapping = dict(pairs)
        entries = [e for e in listing["tree"] if e["type"] == "blob"]
        hosted = {e["path"]: e for e in entries}
        if (
            len(hosted) != len(entries)
            or any(e["type"] == "commit" for e in listing["tree"])
            or set(hosted) != {q for _, q in pairs}
            or any(mapping.get(n) != n for n in CLI_REQUIRED)
        ):
            return False
        tracked = _tracked(root)
        config = root / ".github/repo-split.conf"
        if (tracked is None or config.resolve() != config
                or tracked.get(".github/repo-split.conf") != ("100644", blob(config))):
            return False
        for name in CLI_TEST_PRIVATE:
            path = root / name
            if path.is_symlink() or not path.is_file():
                return False
        for directory in CLI_DIRS:
            local, depth = set(), directory.count("/") + 1
            for item in (root / directory).iterdir():
                if item.is_symlink():
                    return False
                if item.is_dir():
                    continue
                if not item.is_file():
                    return False
                local.add(directory + "/" + item.name)
            hosted_names = {
                n
                for n in hosted
                if n.startswith(directory + "/") and n.count("/") == depth
            }
            if local != hosted_names:
                return False
        if any(item.is_symlink() for item in (root / CLI_TEST_DIR).rglob("*")):
            return False
        local_tests = {
            item.relative_to(root).as_posix()
            for item in (root / CLI_TEST_DIR).rglob("*")
            if not item.is_dir() and not item.is_symlink() and "__pycache__" not in item.parts
        }
        hosted_tests = {n for n in hosted if n.startswith(CLI_TEST_DIR + "/")}
        if local_tests - set(CLI_TEST_PRIVATE) != hosted_tests:
            return False
        for private, name in pairs:
            entry, path = hosted[name], root / private
            mode, tracked_sha = tracked.get(private, ("", ""))
            if (
                not path.is_file()
                or path.is_symlink()
                or path.resolve() != path
                or mode not in ("100644", "100755")
            ):
                return False
            content = blob(path)
            if (
                tracked_sha != content
                or entry["sha"] != content
                or entry["mode"] != mode
                or entry["mode"]
                != ("100755" if path.stat().st_mode & 0o100 else "100644")
            ):
                return False
        if pinned is None and fetch("branches/main")["commit"]["sha"] != sha:
            return False
        if capture is not None:
            capture.update(lock)
        return True
    if wrappers:
        couriers = public.get(COURIERS, {})
        if (couriers.get("mode"), couriers.get("sha")) != (
            "100644",
            "0452345c2ceea6f31bede4894d38009af6fc448f",
        ):
            return False
        # A local fixture may be exported only as the identical reviewed file.
        # Inspect the complete listing so a tree or gitlink cannot imply absence.
        config_entries = [
            e for e in listing["tree"] if e["path"].endswith("/conftest.py")
        ]
        hosted_configs = {e["path"] for e in config_entries}
        if len(hosted_configs) != len(config_entries) or any(
            e["type"] != "blob" or e["mode"] != "100644" for e in config_entries
        ):
            return False
        if hosted_configs - set(LOCAL_CONFIGS) != set(SIBLINGS):
            return False
        configs = {
            path.relative_to(root).as_posix()
            for directory in ("install/tests", "orchestration/tests", "tests", "tools")
            for path in (root / directory).rglob("conftest.py")
        }
        if configs != set(SIBLINGS) | set(LOCAL_CONFIGS):
            return False
        for name, pin in LOCAL_CONFIGS.items():
            path = root / name
            if name in hosted_configs and public[name]["sha"] != pin:
                return False
            if path.resolve() != path or not path.is_file() or blob(path) != pin:
                return False
        imports = sys.stdlib_module_names | {"yaml", "_yaml", "pytest"}
        for directory in (root, root / "tests", root / "install"):
            if directory.is_dir() and any(
                item.name.split(".")[0] in imports for item in directory.iterdir()
            ):
                return False
        for name, (private_pin, hosted_pin) in SIBLINGS.items():
            path = root / name
            if (
                not path.is_file()
                or path.resolve() != path
                or blob(path) != private_pin
                or public[name]["sha"] not in (hosted_pin, *COMPAT_SIBLING_HOSTED.get(name, ()))
                or public[name]["mode"] != "100644"
            ):
                return False
        for directory in {name.rsplit("/", 1)[0] for name in WRAPPER_INPUTS}:
            names = set()
            for item in (root / directory).iterdir():
                if item.is_symlink():
                    return False
                if item.name == "__pycache__" and item.is_dir():
                    continue
                if not item.is_file():
                    return False
                names.add(directory + "/" + item.name)
            hosted = {name for name in public if name.startswith(directory + "/")}
            if names != hosted:
                return False
            for name in hosted:
                if blob(root / name) != public[name]["sha"]:
                    return False
        inputs = (*WRAPPERS, *WRAPPER_INPUTS)
        if chat:
            # The launcher imports hw_run_adoption from the verified wrap tree.
            # Its own directory precedes stdlib modules on the search path.
            for item in (root / "bin").iterdir():
                if (
                    item.is_symlink()
                    or not item.is_file()
                    or item.name.split(".")[0] in imports
                ):
                    return False
            for entry in listing["tree"]:
                name = entry["path"]
                if name.startswith("bin/") and (
                    name.count("/") != 1
                    or entry["type"] != "blob"
                    or entry["mode"] not in ("100644", "100755")
                    or name[4:].split(".")[0] in imports
                ):
                    return False
            if public.get("bin/hw-chat", {}).get("mode") != "100755":
                return False
            inputs += (*CHAT, "bin/hw-chat")
    else:
        fixtures = set()
        for path in (root / FIXTURES).rglob("*"):
            if path.is_symlink():
                return False
            if not path.is_dir():
                fixtures.add(path.relative_to(root).as_posix())
        if not fixtures or fixtures != {k for k in public if k.startswith(FIXTURES)}:
            return False
        inputs = (*SUITES, *MODULES, *fixtures)
    for name in inputs:
        if name not in public:
            return False
        path = root / name
        if not path.is_file() or path.is_symlink() or path.resolve() != path:
            return False
        if public[name]["mode"] != (
            "100755" if path.stat().st_mode & 0o100 else "100644"
        ) or public[name]["sha"] != blob(path):
            return False
    return True


def _scope(root):
    """Bind job outputs to this trusted dispatch, attempt and exact checkout."""
    sha = os.getenv("GITHUB_SHA", "")
    run = os.getenv("GITHUB_RUN_ID", "")
    attempt = os.getenv("GITHUB_RUN_ATTEMPT", "")
    if (os.getenv("GITHUB_WORKFLOW_REF") !=
            "Vostos007/hollywool-agents/.github/workflows/nightly.yml@refs/heads/main"
            or os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.getenv("GITHUB_REF") != "refs/heads/main"
            or os.getenv("GITHUB_REPOSITORY") != "Vostos007/hollywool-agents"
            or not re.fullmatch("[0-9a-f]{40}", sha)
            or not all(re.fullmatch("[1-9][0-9]*", v) for v in (run, attempt))):
        return None
    head = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=root,
                          capture_output=True, text=True, timeout=10)
    if head.returncode or head.stdout.strip() != sha:
        return None
    return [sha, run, attempt]


def capture_cli(root):
    scope = _scope(root)
    lock = {}
    if scope and verified(root, fetch=get, cli=True, capture=lock):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            print("cli_snapshot=" + json.dumps([scope, lock], separators=(",", ":")), file=out)


def _cli_verified(root):
    snapshot = os.getenv("HW_NIGHTLY_CLI_SNAPSHOT")
    if not snapshot:
        return verified(root, fetch=get, cli=True)
    scope, lock = json.loads(snapshot)
    current = _scope(root)
    if (current and isinstance(scope, list) and len(scope) == 3
            and scope[:2] == current[:2] and isinstance(scope[2], str)
            and re.fullmatch("[1-9][0-9]*", scope[2]) and int(scope[2]) < int(current[2])):
        # A partial rerun inherits needs from the original window job. Start fresh.
        return verified(root, fetch=get, cli=True)
    return bool(scope and scope == current and isinstance(lock, dict)
                and verified(root, fetch=get, cli=True, pinned=lock))


def remaining(root, targets):
    if (
        os.getenv("GITHUB_REPOSITORY") != "Vostos007/hollywool-agents"
        or os.getenv("GITHUB_REF") != "refs/heads/main"
        or os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch"
    ):
        return targets
    local = targets
    # Share immutable run, job and tree responses only within this decision.
    fetch = functools.cache(get)
    for suites, label in (
        (SUITES, "memory"),
        (WRAPPERS, "wrapper"),
        (CHAT, "chat"),
        (CLI_SUITES, "cli"),
    ):
        if not set(local).intersection(suites):
            continue
        try:
            if suites == SUITES:
                ok = verified(root)
            elif suites == CLI_SUITES:
                ok = _cli_verified(root)
            else:
                ok = verified(root, fetch=fetch, wrappers=True, chat=suites == CHAT)
        except (
            subprocess.SubprocessError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            RecursionError,
            AttributeError,
            http.client.HTTPException,
        ):
            ok = False
        if ok:
            rest = [t for t in local if t not in suites]
            if rest:
                print(
                    f"Public {label} checks credited: {len(local) - len(rest)} files",
                    flush=True,
                )
                local = rest
            else:
                print(f"Keeping {label} tests to avoid an empty shard.", flush=True)
            continue
        print(f"No usable {label} credit. Keeping local tests.", flush=True)
    return local


if __name__ == "__main__":
    capture_cli(Path(__file__).resolve().parents[2])
