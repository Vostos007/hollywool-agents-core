"""Hosted credit requires verified inputs for each package."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


@pytest.fixture
def proof(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / ".github/checks")
    )
    import public_memory as m

    lock = {"commit": "a" * 40, "tree": "b" * 40, "run": 123, "workflow_blob": "c" * 40}
    (tmp_path / "public.lock").write_text(json.dumps(lock))
    run = {
        "id": 123,
        "repository": {"id": 1498371695, "full_name": m.REPO},
        "event": "push",
        "head_branch": "main",
        "head_sha": lock["commit"],
        "head_commit": {"tree_id": lock["tree"]},
        "path": m.WORKFLOW,
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "run_started_at": datetime.now(timezone.utc).isoformat(),
    }
    entries = [{"type": "blob", "path": m.WORKFLOW, "sha": lock["workflow_blob"]}]
    for name in (*m.SUITES, *m.MODULES, m.FIXTURES + "fixture"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
        entries.append(
            {"type": "blob", "path": name, "sha": m.blob(path), "mode": "100644"}
        )
    listing = {"sha": lock["tree"], "truncated": False, "tree": entries}
    return m, tmp_path, run, listing


@pytest.mark.parametrize(
    "change",
    [
        "pass",
        "renewed",
        "failed_refresh",
        "stale_refresh",
        "wrong_event",
        "wrong_revision",
        "missing_refresh",
        "skipped",
        "link",
        "mode",
        "missing_step",
        "renamed",
        "failed",
        "stale",
        "sha",
        "tree",
        "workflow",
        "attempt",
        "extra",
        "module",
        "test",
        "fixture",
        "plugin",
        "partial",
        "branch",
    ],
)
def test_proof(proof, change):
    m, root, run, listing = proof
    if change == "failed":
        run["conclusion"] = "failure"
    if change == "stale":
        run["run_started_at"] = (
            datetime.now(timezone.utc) - timedelta(days=2)
        ).isoformat()
    if change == "sha":
        run["head_sha"] = "d" * 40
    if change == "tree":
        listing["sha"] = "e" * 40
    if change == "workflow":
        listing["tree"][0]["sha"] = "d" * 40
    if change == "attempt":
        run["run_attempt"] = 2
    if change == "extra":
        (root / m.FIXTURES / "extra").touch()
    if change == "module":
        (root / m.MODULES[0]).write_text("changed")
    if change == "test":
        (root / m.SUITES[0]).write_text("changed")
    if change == "fixture":
        (root / m.FIXTURES / "fixture").write_text("changed")
    if change == "plugin":
        (root / "conftest.py").touch()
    if change == "partial":
        listing["truncated"] = True
    if change == "branch":
        run["head_branch"] = "other"
    jobs = {
        "total_count": 1,
        "jobs": [
            {
                "run_id": 123,
                "name": "preview-result",
                "head_sha": run["head_sha"],
                "conclusion": "success",
                "steps": [
                    {
                        "name": "Test every exported Python suite",
                        "conclusion": "skipped" if change == "skipped" else "success",
                    }
                ],
            }
        ],
    }
    if change == "link":
        (root / m.FIXTURES / "link").symlink_to(root, target_is_directory=True)
    if change == "mode":
        listing["tree"][1]["mode"] = "100755"
    if change == "missing_step":
        jobs["jobs"][0]["steps"] = []
    if change == "renamed":
        run["repository"]["id"] += 1

    schedule = change in {
        "renewed",
        "failed_refresh",
        "stale_refresh",
        "wrong_event",
        "wrong_revision",
        "missing_refresh",
    }
    if schedule:
        run.update(id=456, event="schedule")
        jobs["jobs"][0]["run_id"] = 456
        if change == "failed_refresh":
            run["conclusion"] = "failure"
        if change == "stale_refresh":
            run["run_started_at"] = (
                datetime.now(timezone.utc) - timedelta(days=2)
            ).isoformat()
        if change == "wrong_event":
            run["event"] = "pull_request"
        if change == "wrong_revision":
            run["head_sha"] = "f" * 40

    def fetch(path):
        if path.startswith("actions/workflows/"):
            assert "event=schedule&head_sha=" + "a" * 40 in path
            return {
                "total_count": int(schedule),
                "workflow_runs": [{"id": 456}]
                if schedule and change != "missing_refresh"
                else [],
            }
        if path.startswith("actions/runs/"):
            assert path.split("/")[2] == str(run["id"])
        if path.endswith("/jobs"):
            return jobs
        return run if path.startswith("actions/") else listing

    assert m.verified(root, fetch) == (change in {"pass", "renewed"})


def test_complete_fallback(proof, monkeypatch):
    m, root, _, _ = proof
    for name, value in (
        ("GITHUB_REPOSITORY", "Vostos007/hollywool-agents"),
        ("GITHUB_REF", "refs/heads/main"),
        ("GITHUB_EVENT_NAME", "workflow_dispatch"),
    ):
        monkeypatch.setenv(name, value)
    targets = [*m.SUITES, "private.py"]
    monkeypatch.setattr(m, "verified", lambda root: True)
    assert m.remaining(root, targets) == ["private.py"]

    def offline(root):
        raise TimeoutError

    monkeypatch.setattr(m, "verified", offline)
    assert m.remaining(root, targets) == targets


@pytest.mark.parametrize(
    "key", ["GITHUB_REPOSITORY", "GITHUB_REF", "GITHUB_EVENT_NAME"]
)
def test_other_context_never_requests_proof(proof, monkeypatch, key):
    m, root, _, _ = proof
    monkeypatch.setenv("GITHUB_REPOSITORY", "Vostos007/hollywool-agents")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv(key, "other")
    monkeypatch.setattr(m, "verified", lambda root: pytest.fail("unexpected request"))
    targets = [*m.SUITES, "private.py"]
    assert m.remaining(root, targets) == targets


@pytest.mark.parametrize(
    "change",
    [
        "chat_same",
        "chat_changed",
        "chat_mode",
        "chat_missing",
        "chat_local_shadow",
        "chat_public_shadow",
        "chat_link",
        "chat_suite_changed",
        "defaults_missing_hosted",
        "defaults_missing_both",
        "defaults_mismatch",
        "defaults_mode",
        "couriers_old_sample",
        "couriers_mismatch",
        "couriers_same_unpinned",
        "couriers_missing_local",
        "couriers_missing_hosted",
        "couriers_missing_both",
        "couriers_local_mode",
        "couriers_hosted_mode",
        "couriers_mode_both",
        "installer_same",
        "installer_changed",
        "installer_executable",
        "installer_local_changed",
        "hh_exact",
        "hh_changed",
        "hh_public",
        "hh_link",
        "hh_missing",
        "installer_link",
        "installer_directory",
        "installer_private",
        "pass",
        "wrong_workflow",
        "suite",
        "link",
        "mode",
        "root",
        "sibling",
        "private_sibling",
        "extra_sibling",
        "sibling_mode",
        "missing_sibling",
        "linked_sibling",
        "extra_module",
        "root_shadow",
        "tests_shadow",
        "new_config",
        "changed_script",
        "extra_package",
        "module",
        "plugin",
        "missing",
        "schedule",
        "stale",
    ],
)
def test_wrappers_require_a_full_push(proof, change, monkeypatch):
    m, root, run, listing = proof
    monkeypatch.setattr(m, "LOCAL_CONFIGS", {})
    sibling = root / "tools/other/conftest.py"
    sibling.parent.mkdir(parents=True, exist_ok=True)
    sibling.write_text("fixture")
    monkeypatch.setattr(
        m, "SIBLINGS", {"tools/other/conftest.py": (m.blob(sibling), "d" * 40)}
    )
    listing["tree"].append(
        {
            "path": "tools/other/conftest.py",
            "type": "blob",
            "mode": "100644",
            "sha": "d" * 40,
        }
    )
    if change.startswith("installer_"):
        name = "install/tests/conftest.py"
        fixture = root / name
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_text("reviewed installer fixture")
        pin = m.blob(fixture)
        monkeypatch.setattr(m, "LOCAL_CONFIGS", {name: pin})
        if change != "installer_private":
            listing["tree"].append(
                {
                    "path": name,
                    "mode": {
                        "installer_executable": "100755",
                        "installer_link": "120000",
                        "installer_directory": "040000",
                    }.get(change, "100644"),
                    "type": "tree" if change == "installer_directory" else "blob",
                    "sha": "a" * 40 if change == "installer_changed" else pin,
                }
            )
        if change == "installer_local_changed":
            fixture.write_text("different")
    if change == "extra_sibling":
        listing["tree"].append({**listing["tree"][-1], "path": "extra/conftest.py"})
    if change == "sibling_mode":
        listing["tree"][-1]["mode"] = "100755"
    if change == "missing_sibling":
        sibling.unlink()
    if change == "linked_sibling":
        copy = sibling.with_suffix(".copy")
        sibling.rename(copy)
        sibling.symlink_to(copy)
    if change == "sibling":
        listing["tree"][-1]["sha"] = "e" * 40
    if change == "private_sibling":
        sibling.write_text("new")
    defaults = "tools/hw-run/wrap/horcachat_defaults.json"
    couriers = "tools/hw-run/wrap/couriers.json"
    for name in dict.fromkeys((*m.WRAPPERS, defaults, *m.WRAPPER_INPUTS)):
        if name == couriers or (name == defaults and change == "defaults_missing_both"):
            continue
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(name)
        entry = {"path": name, "type": "blob", "mode": "100644", "sha": m.blob(p)}
        if name == defaults:
            if change == "defaults_missing_hosted":
                continue
            if change == "defaults_mismatch":
                p.write_text("changed")
            if change == "defaults_mode":
                entry["mode"] = "100755"
        listing["tree"].append(entry)
    if change == "root":
        (root / "conftest.py").touch()
    if change == "root_shadow":
        (root / "yaml.py").touch()
    if change == "tests_shadow":
        (root / "tests/yaml").mkdir()
    if change == "new_config":
        (root / "tests/new").mkdir()
        (root / "tests/new/conftest.py").touch()
    if change == "changed_script":
        extra = p.with_name("hw_run_courier.py")
        extra.write_text("changed")
        listing["tree"].append(
            {
                "path": extra.relative_to(root).as_posix(),
                "type": "blob",
                "mode": "100644",
                "sha": "a" * 40,
            }
        )
    if change == "extra_module":
        (root / m.WRAPPER_INPUTS[-1]).with_name("yaml.py").touch()
    if change == "extra_package":
        (root / m.WRAPPER_INPUTS[0]).with_name("yaml").mkdir()
    if change == "suite":
        (root / m.WRAPPERS[0]).write_text("new")
    if change == "link":
        copy = p.with_suffix(".copy")
        p.rename(copy)
        p.symlink_to(copy)
    if change == "mode":
        listing["tree"][-1]["mode"] = "100755"
    listing["tree"][0]["sha"] = m.FULL_WORKFLOW
    lock = root / "public.lock"
    lock.write_text(
        json.dumps({**json.loads(lock.read_text()), "workflow_blob": m.FULL_WORKFLOW})
    )
    if change == "module":
        (root / m.WRAPPER_INPUTS[-1]).write_text("different")
    if change.startswith("hh_"):
        hh = root / "tests/conftest.py"
        hh.write_text("reviewed private fixture")
        pin = m.blob(hh)
        monkeypatch.setattr(m, "LOCAL_CONFIGS", {"tests/conftest.py": pin})
        if change == "hh_changed":
            hh.write_text("changed")
        if change == "hh_public":
            listing["tree"].append(
                {
                    "path": "tests/conftest.py",
                    "type": "blob",
                    "mode": "100644",
                    "sha": pin,
                }
            )
        if change == "hh_link":
            hh.rename(hh.with_suffix(".copy"))
            hh.symlink_to(hh.with_suffix(".copy"))
        if change == "hh_missing":
            hh.unlink()
    if change == "plugin":
        (root / "tests/conftest.py").touch()
    if change == "missing":
        listing["tree"].pop()
    path = root / couriers
    path.write_bytes((Path(__file__).resolve().parents[1] / couriers).read_bytes())
    courier_entry = {
        "path": couriers,
        "type": "blob",
        "mode": "100644",
        "sha": "0452345c2ceea6f31bede4894d38009af6fc448f",
    }
    if change == "couriers_old_sample":
        courier_entry["sha"] = "dc1c3d4fae3a1ac9d8dccffd0e03d0e195072451"
    if change in {"couriers_mismatch", "couriers_same_unpinned"}:
        path.write_text("{}")
        if change == "couriers_same_unpinned":
            courier_entry["sha"] = m.blob(path)
    if change in {"couriers_local_mode", "couriers_mode_both"}:
        path.chmod(0o755)
    if change in {"couriers_hosted_mode", "couriers_mode_both"}:
        courier_entry["mode"] = "100755"
    if change in {"couriers_missing_local", "couriers_missing_both"}:
        path.unlink()
    if change not in {"couriers_missing_hosted", "couriers_missing_both"}:
        listing["tree"].append(courier_entry)
    if change == "wrong_workflow":
        listing["tree"][0]["sha"] = "c" * 40
        lock.write_text(
            json.dumps({**json.loads(lock.read_text()), "workflow_blob": "c" * 40})
        )
    if change == "schedule":
        run["event"] = "schedule"
    if change == "stale":
        run["run_started_at"] = (
            datetime.now(timezone.utc) - timedelta(days=2)
        ).isoformat()

    def fetch(path):
        if path == "actions/runs/123":
            return run
        if path.endswith("/jobs"):
            return {
                "total_count": 1,
                "jobs": [
                    {
                        "run_id": 123,
                        "head_sha": run["head_sha"],
                        "name": "preview-result",
                        "conclusion": "success",
                        "steps": [
                            {
                                "name": "Test every exported Python suite",
                                "conclusion": "success",
                            }
                        ],
                    }
                ],
            }
        assert path.startswith("git/trees/")
        return listing

    if change.startswith("chat_"):
        for name in ("tests/test_hw_chat.py", "bin/hw-chat"):
            target = root / name
            target.parent.mkdir(exist_ok=True)
            target.write_text(name)
            executable = name.startswith("bin/")
            target.chmod(0o755 if executable else 0o644)
            listing["tree"].append(
                {
                    "path": name,
                    "type": "blob",
                    "sha": m.blob(target),
                    "mode": "100755" if executable else "100644",
                }
            )
        if change == "chat_changed":
            target.write_text("changed")
        if change == "chat_suite_changed":
            (root / "tests/test_hw_chat.py").write_text("different")
        if change == "chat_mode":
            listing["tree"][-1]["mode"] = "100644"
        if change == "chat_missing":
            listing["tree"].pop()
        if change == "chat_link":
            target.rename(target.with_name("copy"))
            target.symlink_to("copy")
        if change == "chat_local_shadow":
            (root / "bin/json.py").touch()
        if change == "chat_public_shadow":
            listing["tree"].append(
                {**listing["tree"][-1], "path": "bin/json/__init__.py"}
            )
        assert m.verified(root, fetch, wrappers=True)
        assert m.verified(root, fetch, wrappers=True, chat=True) == (
            change == "chat_same"
        )
        return
    assert m.verified(root, fetch, wrappers=True) == (
        change in {"pass", "installer_same", "installer_private", "hh_exact"}
    )


def test_package_outage_is_local(proof, monkeypatch):
    m, root, _, _ = proof
    monkeypatch.setenv("GITHUB_REPOSITORY", "Vostos007/hollywool-agents")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")

    def only_wrappers(root, *, wrappers=False, **kwargs):
        if not wrappers:
            raise TimeoutError
        return True

    monkeypatch.setattr(m, "verified", only_wrappers)
    assert m.remaining(root, [*m.SUITES, *m.WRAPPERS, "extra.py"]) == [
        *m.SUITES,
        "extra.py",
    ]
    assert m.remaining(root, list(m.WRAPPERS)) == list(m.WRAPPERS)

    def only_memory(root, *, wrappers=False, **kwargs):
        if wrappers:
            raise TimeoutError
        return True

    monkeypatch.setattr(m, "verified", only_memory)
    assert m.remaining(root, [*m.SUITES, *m.WRAPPERS, "extra.py"]) == [
        *m.WRAPPERS,
        "extra.py",
    ]


def test_chat_fallback_reuses_only_current_proof(proof, monkeypatch):
    m, root, _, _ = proof
    monkeypatch.setenv("GITHUB_REPOSITORY", "Vostos007/hollywool-agents")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    requests = []

    def fake_get(path):
        requests.append(path)
        return len(requests)

    def verify(root, *, fetch, wrappers, chat):
        assert wrappers
        fetch("shared")
        return not chat

    monkeypatch.setattr(m, "get", fake_get)
    monkeypatch.setattr(m, "verified", verify)
    for count in (1, 2):
        assert m.remaining(root, [*m.WRAPPERS, *m.CHAT]) == list(m.CHAT)
        assert len(requests) == count
    monkeypatch.setattr(m, "verified", lambda *args, **kwargs: True)
    assert m.remaining(root, list(m.CHAT)) == list(m.CHAT)


@pytest.mark.parametrize(
    "change", ["pass", "failed", "expired", "skipped", "wrong", "no_marker"]
)
def test_schedule_reuse_needs_real_push(proof, change):
    m, root, push, listing = proof
    lock = root / "public.lock"
    lock.write_text(
        json.dumps({**json.loads(lock.read_text()), "workflow_blob": m.LEGACY_REUSE_WORKFLOW})
    )
    listing["tree"][0]["sha"] = m.LEGACY_REUSE_WORKFLOW
    scheduled = dict(push, id=456, event="schedule")
    if change == "failed":
        push["conclusion"] = "failure"
    if change == "expired":
        push["run_started_at"] = (
            datetime.now(timezone.utc) - timedelta(days=1)
        ).isoformat()
    if change == "wrong":
        push["head_sha"] = "e" * 40

    def fetch(path):
        if path.startswith("actions/workflows/"):
            return {"total_count": 1, "workflow_runs": [{"id": 456}]}
        if path.startswith("git/"):
            return listing
        run = scheduled if "/456" in path else push
        if not path.endswith("/jobs"):
            return run
        skip = run is scheduled or change == "skipped"
        steps = [
            {
                "name": "Test every exported Python suite",
                "conclusion": "skipped" if skip else "success",
            }
        ]
        if change != "no_marker":
            steps.append({"name": "Check recent full push", "conclusion": "success"})
        return {
            "total_count": 1,
            "jobs": [
                {
                    "name": "preview-result",
                    "run_id": run["id"],
                    "head_sha": run["head_sha"],
                    "conclusion": "success",
                    "steps": steps,
                }
            ],
        }

    assert m.verified(root, fetch) == (change == "pass")


@pytest.mark.parametrize(
    "change",
    [
        "pass_push",
        "pass_schedule_reuse",
        "pass_schedule_direct",
        "missing_shard",
        "failed_shard",
        "wrong_shard_sha",
        "missing_verify_step",
        "schedule_unskipped_shard",
    ],
)
def test_matrix_workflow_proof(proof, change):
    m, root, push, listing = proof
    lock = root / "public.lock"
    lock.write_text(
        json.dumps({**json.loads(lock.read_text()), "workflow_blob": m.REUSE_WORKFLOW})
    )
    listing["tree"][0]["sha"] = m.REUSE_WORKFLOW
    scheduled = dict(push, id=456, event="schedule")
    use_schedule = change in {
        "pass_schedule_reuse",
        "pass_schedule_direct",
        "schedule_unskipped_shard",
    }

    def push_jobs():
        items = []
        for idx in range(6):
            if change == "missing_shard" and idx == 2:
                continue
            items.append({
                "name": f"shard ({idx})",
                "run_id": push["id"],
                "head_sha": "e" * 40 if (change == "wrong_shard_sha" and idx == 1) else push["head_sha"],
                "conclusion": "failure" if (change == "failed_shard" and idx == 3) else "success",
                "steps": [{"name": "Test exported Python shard", "conclusion": "success"}],
            })
        items.append({
            "name": "preview-result",
            "run_id": push["id"],
            "head_sha": push["head_sha"],
            "conclusion": "success",
            "steps": [] if change == "missing_verify_step" else [
                {"name": "Verify matrix shards", "conclusion": "success"},
            ],
        })
        return {"total_count": len(items), "jobs": items}

    def schedule_jobs():
        direct = change == "pass_schedule_direct"
        steps = [
            {
                "name": "Test every exported Python suite",
                "conclusion": "success" if direct else "skipped",
            },
            {
                "name": "Check recent full push",
                "conclusion": "success",
            },
        ]
        items = [
            {
                "name": "shard",
                "run_id": scheduled["id"],
                "head_sha": scheduled["head_sha"],
                "conclusion": "failure" if change == "schedule_unskipped_shard" else "skipped",
                "steps": [],
            },
            {
                "name": "preview-result",
                "run_id": scheduled["id"],
                "head_sha": scheduled["head_sha"],
                "conclusion": "success",
                "steps": steps,
            },
        ]
        return {"total_count": len(items), "jobs": items}

    def fetch(path):
        if path.startswith("actions/workflows/"):
            if use_schedule:
                return {"total_count": 1, "workflow_runs": [{"id": 456}]}
            return {"total_count": 0, "workflow_runs": []}
        if path.startswith("git/"):
            return listing
        if "/456" in path:
            return schedule_jobs() if path.endswith("/jobs") else scheduled
        return push_jobs() if path.endswith("/jobs") else push

    assert m.verified(root, fetch) == change.startswith("pass_")
