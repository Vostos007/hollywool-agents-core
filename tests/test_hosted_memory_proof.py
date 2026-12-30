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
        "cap_same",
        "cap_changed",
        "cap_private",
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
    if change.startswith("cap_"):
        cap = root / "tools/hw-run/wrap/orchestrator_cap.py"
        cap.write_text("exported")
        if change != "cap_private":
            listing["tree"].append(dict(path=cap.relative_to(root).as_posix(), type="blob",
                                        mode="100644", sha=m.blob(cap)))
        if change == "cap_changed":
            cap.write_text("different")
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
        change in {"pass", "cap_same", "installer_same", "installer_private", "hh_exact"}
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


CLI_FILES = {
    "bin/hw-merge": "100755",
    "bin/hw-review": "100755",
    "bin/hw-run": "100755",
    "tools/hw-run/hw_run.py": "100644",
    "tools/hw-run/hw_verdict.py": "100644",
    "tools/hw_merge.py": "100644",
    "tools/hw_review.py": "100644",
    "tools/hw_review_runtime.py": "100644",
    "tools/tests/test_decision_board_browser.py": "100644",
    "tools/tests/test_hw_review.py": "100644",
    "tools/tests/test_hw_review_cli.py": "100644",
}


@pytest.fixture
def cli_proof(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / ".github/checks")
    )
    import public_memory as m

    preview = tmp_path / "public/workflows/preview.yml"
    preview.parent.mkdir(parents=True)
    preview.write_text("preview workflow")
    fake_blob = m.blob(preview)
    monkeypatch.setattr(m, "REUSE_WORKFLOW", fake_blob)
    monkeypatch.setattr(m, "MATRIX_WORKFLOWS", (fake_blob,))
    lock = {
        "commit": "a" * 40,
        "tree": "b" * 40,
        "run": 123,
        "workflow_blob": fake_blob,
    }
    (tmp_path / "public.lock").write_text(json.dumps(lock))
    lines = [
        f"PUBLIC_REPO={m.REPO}",
        "SCHEME=snapshot",
        "PREFIX=.",
        "ADOPT=" + "0" * 40,
        "INCLUDE=public/workflows/preview.yml:.github/workflows/preview.yml",
    ]
    lines += [f"INCLUDE={name}" for name in sorted(CLI_FILES) if not name.endswith("browser.py")]
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/repo-split.conf").write_text("\n".join(lines) + "\n")
    tracked = {"public/workflows/preview.yml": ("100644", fake_blob),
               ".github/repo-split.conf": ("100644", m.blob(tmp_path / ".github/repo-split.conf"))}
    entries = [
        {
            "type": "blob",
            "path": ".github/workflows/preview.yml",
            "mode": "100644",
            "sha": fake_blob,
        }
    ]
    for name, mode in sorted(CLI_FILES.items()):
        if name.endswith("browser.py"):
            continue
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
        if mode == "100755":
            path.chmod(0o755)
        sha = m.blob(path)
        tracked[name] = (mode, sha)
        entries.append({"type": "blob", "path": name, "mode": mode, "sha": sha})
    # Reviewed private-only sibling stays local and unexported.
    browser = tmp_path / "tools/tests/test_decision_board_browser.py"
    browser.write_text("private sibling")
    monkeypatch.setattr(m, "_tracked", lambda root: dict(tracked))
    listing = {"sha": lock["tree"], "truncated": False, "tree": entries}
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
    head = {
        "name": "main",
        "commit": {
            "sha": lock["commit"],
            "commit": {"tree": {"sha": lock["tree"]}},
        },
    }
    push_runs = {
        "total_count": 1,
        "workflow_runs": [{"id": 123, "head_sha": lock["commit"]}],
    }
    return m, tmp_path, lock, run, listing, head, push_runs, tracked


@pytest.mark.parametrize(
    "change",
    [
        "pass",
        "stale",
        "attempt",
        "failed",
        "renamed",
        "branch",
        "missing_shard",
        "extra_shard",
        "dup_shard",
        "wrong_workflow",
        "moved_main",
        "moved_tree",
        "not_latest",
        "no_push",
        "push_sha",
        "tree_sha",
        "truncated",
        "extra_public",
        "missing_public",
        "public_mode",
        "local_changed",
        "local_missing",
        "local_link",
        "tracked_sha",
        "tracked_mode",
        "moved_during_check",
        "conf_dirty",
        "conf_traversal",
        "conf_unknown",
        "conf_dup",
        "conf_repo",
        "conf_mapping",
        "required_missing",
        "conftest_local",
        "conftest_public",
        "private_module",
        "private_dir",
        "gitlink",
    ],
)
def test_cli_credit_needs_current_main_matrix_push(cli_proof, change, monkeypatch):
    m, root, _lock, run, listing, head, push_runs, tracked = cli_proof
    name = "tools/tests/test_hw_review_cli.py"
    if change == "stale":
        run["run_started_at"] = (
            datetime.now(timezone.utc) - timedelta(days=2)
        ).isoformat()
    if change == "attempt":
        run["run_attempt"] = 2
    if change == "failed":
        run["conclusion"] = "failure"
    if change == "renamed":
        run["repository"]["id"] += 1
    if change == "branch":
        run["head_branch"] = "dev"
    if change == "wrong_workflow":
        listing["tree"][0]["sha"] = "c" * 40
    if change == "pass":
        (root / "public.lock").write_text("{}")
    if change == "moved_main":
        head["commit"]["sha"] = "d" * 40
    if change == "moved_tree":
        head["commit"]["commit"]["tree"]["sha"] = "d" * 40
    if change == "not_latest":
        push_runs["workflow_runs"][0]["id"] = 999
    if change == "no_push":
        push_runs.update(total_count=0, workflow_runs=[])
    if change == "push_sha":
        push_runs["workflow_runs"][0]["head_sha"] = "d" * 40
    if change == "tree_sha":
        listing["sha"] = "e" * 40
    if change == "truncated":
        listing["truncated"] = True
    if change == "extra_public":
        listing["tree"].append(
            {"type": "blob", "path": "docs/extra.md", "mode": "100644", "sha": "1" * 40}
        )
    if change == "missing_public":
        listing["tree"] = [e for e in listing["tree"] if e["path"] != "bin/hw-run"]
    if change == "public_mode":
        for entry in listing["tree"]:
            if entry["path"] == "tools/hw_review.py":
                entry["mode"] = "100755"
    if change == "local_changed":
        (root / name).write_text("changed")
    if change == "local_missing":
        (root / "bin/hw-run").unlink()
    if change == "local_link":
        module = root / "tools/hw_review.py"
        module.unlink()
        module.symlink_to(root / "public.lock")
    if change == "tracked_sha":
        tracked[name] = ("100644", "d" * 40)
    if change == "tracked_mode":
        tracked[name] = ("100755", tracked[name][1])
    if change in {"conf_dirty", "conf_traversal"}:
        conf = root / ".github/repo-split.conf"
        conf.write_text(conf.read_text() + ("# dirty" if change == "conf_dirty" else "INCLUDE=../outside"))
    if change == "conf_unknown":
        conf = root / ".github/repo-split.conf"
        conf.write_text(conf.read_text() + "MYSTERY=1\n")
    if change == "conf_dup":
        conf = root / ".github/repo-split.conf"
        conf.write_text(conf.read_text() + f"INCLUDE={name}\n")
    if change == "conf_repo":
        conf = root / ".github/repo-split.conf"
        conf.write_text(conf.read_text().replace(m.REPO, "other/repo"))
    if change == "conf_mapping":
        conf = root / ".github/repo-split.conf"
        conf.write_text(
            conf.read_text().replace(
                "INCLUDE=tools/hw_review.py", "INCLUDE=tools/hw_review.py:tools/other.py"
            )
        )
    if change == "required_missing":
        conf = root / ".github/repo-split.conf"
        conf.write_text(conf.read_text().replace("INCLUDE=bin/hw-run\n", ""))
    if change in {"conftest_local", "conftest_public"}:
        fixture = root / "tools/tests/conftest.py"
        fixture.write_text("fix")
        tracked["tools/tests/conftest.py"] = ("100644", m.blob(fixture))
    if change == "conftest_public":
        conf = root / ".github/repo-split.conf"
        conf.write_text(conf.read_text() + "INCLUDE=tools/tests/conftest.py\n")
        listing["tree"].append(
            {
                "type": "blob",
                "path": "tools/tests/conftest.py",
                "mode": "100644",
                "sha": tracked["tools/tests/conftest.py"][1],
            }
        )
    if change == "private_module":
        (root / "tools/hw-run/private_helper.py").write_text("private")
    if change == "private_dir":
        sibling = root / "tools/tests/test_decision_board_browser.py"
        sibling.unlink()
        sibling.mkdir()
    if change == "gitlink":
        listing["tree"].append({"type": "commit", "path": "sub", "sha": "2" * 40})

    if change.startswith("conf_") and change != "conf_dirty":
        tracked[".github/repo-split.conf"] = ("100644", m.blob(root / ".github/repo-split.conf"))

    shard_step = {"name": "Test exported Python shard", "conclusion": "success"}

    def jobs():
        items = [
            {
                "name": f"shard ({idx})",
                "run_id": run["id"],
                "head_sha": run["head_sha"],
                "conclusion": "success",
                "steps": [dict(shard_step)],
            }
            for idx in range(6)
        ]
        if change == "missing_shard":
            items = items[:5]
        if change == "extra_shard":
            items.append({**items[0], "name": "shard (6)"})
        if change == "dup_shard":
            items.append(dict(items[0]))
        items.append(
            {
                "name": "preview-result",
                "run_id": run["id"],
                "head_sha": run["head_sha"],
                "conclusion": "success",
                "steps": [{"name": "Verify matrix shards", "conclusion": "success"}],
            }
        )
        return {"total_count": len(items), "jobs": items}

    def fetch(path):
        if path == "branches/main":
            return head
        if path == (
            "actions/workflows/preview.yml/runs?branch=main&event=push&per_page=1"
        ):
            return push_runs
        if path.startswith("actions/workflows/"):
            raise AssertionError("cli credit must not consult other workflow runs")
        if path.startswith("git/"):
            if change == "moved_during_check":
                head["commit"]["sha"] = "d" * 40
            return listing
        if path.endswith("/jobs"):
            return jobs()
        if path.startswith("actions/runs/"):
            return run
        raise AssertionError(path)

    captured = {}
    assert m.verified(root, fetch, cli=True, capture=captured) == (change == "pass")
    if change != "pass":
        assert not captured
        return
    assert captured == _lock
    # The second shard may start after a new public export.
    head["commit"]["sha"] = "d" * 40
    assert not m.verified(root, fetch, cli=True)

    def pinned_fetch(path):
        if path.startswith("actions/workflows/preview.yml/runs?branch=main&event=push&head_sha="):
            return push_runs
        return fetch(path)

    assert m.verified(root, pinned_fetch, cli=True, pinned=captured)
    for key, value in (("commit", "d" * 40), ("tree", "e" * 40), ("run", 9),
                       ("workflow_blob", "f" * 40)):
        assert not m.verified(root, pinned_fetch, cli=True, pinned={**captured, key: value})
    run["run_attempt"] = 2
    assert not m.verified(root, pinned_fetch, cli=True, pinned=captured)
    run["run_attempt"] = 1
    run["conclusion"] = "failure"
    assert not m.verified(root, pinned_fetch, cli=True, pinned=captured)
    run["conclusion"] = "success"
    (root / "bin/hw-run").write_text("dirty")
    assert not m.verified(root, pinned_fetch, cli=True, pinned=captured)


def test_cli_credit_is_nightly_only(cli_proof, monkeypatch):
    monkeypatch.delenv("HW_NIGHTLY_CLI_SNAPSHOT", raising=False)
    m, root, *_ = cli_proof
    for name, value in (
        ("GITHUB_REPOSITORY", "Vostos007/hollywool-agents"),
        ("GITHUB_REF", "refs/heads/main"),
        ("GITHUB_EVENT_NAME", "workflow_dispatch"),
    ):
        monkeypatch.setenv(name, value)
    targets = [*m.CLI_SUITES, "private.py"]
    calls = []

    def verify(_root, *, fetch=None, cli=False, wrappers=False, chat=False):
        calls.append((wrappers, chat, cli))
        return cli

    monkeypatch.setattr(m, "verified", verify)
    assert m.remaining(root, targets) == ["private.py"]
    assert calls == [(False, False, True)]
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    assert m.remaining(root, targets) == targets
    assert calls == [(False, False, True)]


def test_snapshot_bound_to_workflow_attempt_checkout_and_run(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / ".github/checks"))
    import public_memory as m

    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q"], check=True)
    commit = [*git, "-c", "user.name=CI", "-c", "user.email=ci@example.org",
              "commit", "-qm", "test", "--allow-empty"]
    subprocess.run(commit, check=True)
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    output = tmp_path / "output"
    env = {"GITHUB_SHA": sha, "GITHUB_RUN_ID": "789", "GITHUB_RUN_ATTEMPT": "1",
           "GITHUB_REPOSITORY": "Vostos007/hollywool-agents",
           "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
           "GITHUB_WORKFLOW_REF": "Vostos007/hollywool-agents/.github/workflows/nightly.yml@refs/heads/main",
           "GITHUB_OUTPUT": str(output)}
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    def verify(root, *, fetch, cli, capture=None, pinned=None):
        assert root == tmp_path and cli
        if capture is not None:
            capture.update(run=123)
            return True
        return pinned == {"run": 123}

    monkeypatch.setattr(m, "verified", verify)
    m.capture_cli(tmp_path)
    name, snapshot = output.read_text().strip().split("=", 1)
    assert name == "cli_snapshot"
    key = "HW_NIGHTLY_CLI_SNAPSHOT"
    monkeypatch.setenv(key, snapshot)
    targets = [*m.CLI_SUITES, "private.py"]
    assert m.remaining(tmp_path, targets) == ["private.py"]
    for k, v in (("GITHUB_RUN_ID", "790"), ("GITHUB_RUN_ATTEMPT", "2"),
                 ("GITHUB_SHA", "e" * 40), ("GITHUB_REF", "refs/heads/pr"),
                 ("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_WORKFLOW_REF", "wrong"),
                 (key, "[null,{}]"), (key, "{")):
        with monkeypatch.context() as patch:
            patch.setenv(k, v)
            assert m.remaining(tmp_path, targets) == targets
    with monkeypatch.context() as patch:
        patch.setenv("GITHUB_RUN_ATTEMPT", "2")
        def fresh(root, *, fetch, cli):
            return cli
        patch.setattr(m, "verified", fresh)
        assert m.remaining(tmp_path, targets) == ["private.py"]
    subprocess.run(commit, check=True)
    assert m.remaining(tmp_path, targets) == targets


@pytest.mark.parametrize("change", ["same", "unknown", "changed", "duplicate", "mode", "link",
                                     "tree", "unmapped", "untracked", "old", "executable", "dirty_map", "linked_map"])
def test_exported_fixture_requires_exact_proof(proof, monkeypatch, tmp_path, change):
    import public_memory as m

    name = "tests/conftest.py"
    path = tmp_path / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("reviewed")
    pin = m.blob(path)
    monkeypatch.setattr(m, "LOCAL_CONFIGS", {name: pin})
    monkeypatch.setattr(m, "_split_map", lambda root: [] if change == "unmapped" else [(name, name)])
    config = tmp_path / ".github/repo-split.conf"
    config.parent.mkdir(exist_ok=True)
    config.write_text("INCLUDE=" + name)
    index = {".github/repo-split.conf": ("100644", m.blob(config))}
    if change != "untracked":
        index[name] = ("100644", pin)
    if change == "dirty_map":
        config.write_text("INCLUDE=" + name + "\n# changed")
    if change == "linked_map":
        config.rename(config.with_suffix(".copy"))
        config.symlink_to(config.with_suffix(".copy"))
    monkeypatch.setattr(m, "_tracked", lambda root: index)
    entry = dict(type="tree" if change == "tree" else "blob",
                 mode="100755" if change == "mode" else "100644",
                 sha="0" * 40 if change == "unknown" else pin)
    if change == "changed":
        path.write_text("other")
    if change == "link":
        path.rename(path.with_suffix(".copy"))
        path.symlink_to(path.with_suffix(".copy"))
    if change == "executable":
        path.chmod(0o755)
    workflow = m.FULL_WORKFLOW if change == "old" else m.REUSE_WORKFLOW
    entries = [entry] * (2 if change == "duplicate" else 1)
    assert m._matching_fixture(tmp_path, name, entries, workflow) == (change == "same")
