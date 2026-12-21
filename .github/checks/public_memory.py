"""Credit standalone, byte-identical suites on trusted nightly main."""

from __future__ import annotations

import functools
import hashlib
import http.client
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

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
# Both reviewed workflows run all suites on push. Only the newer schedule may reuse a push.
FULL_WORKFLOW = "70c46b1f38c710228c50080ce5c72d58ff5b79d2"


LEGACY_REUSE_WORKFLOW = "e2e322fa5657afc6ca52ba467d243f68ca1bac04"
REUSE_WORKFLOW = "bf48d417b27cf2cc7c408f0d597aadae4a2872bd"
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
    "tests/conftest.py": "6bc50d276fe16a24bc4269d574092d71d4cfa36c",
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


def verified(root, fetch=get, *, wrappers=False, chat=False):
    if chat and not wrappers:
        return False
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
    if not wrappers:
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
                # Private only. The exact local blob and real path are checked below.
                if any(entry["path"] == name for entry in listing["tree"]):
                    return False
                continue
            if path.exists() or path.is_symlink() or name in public:
                return False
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
        # Reviewed private-only names cannot shadow imports used by these suites.
        private_only = {
            "tools/hw-run/wrap/orchestrator_cap.py",
        }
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
            if names - private_only != hosted:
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
    for suites, label in ((SUITES, "memory"), (WRAPPERS, "wrapper"), (CHAT, "chat")):
        if not set(local).intersection(suites):
            continue
        try:
            if suites == SUITES:
                ok = verified(root)
            else:
                ok = verified(root, fetch=fetch, wrappers=True, chat=suites == CHAT)
        except (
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
