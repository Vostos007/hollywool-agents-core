"""Решение о пропуске pytest на push в main (hollywool-agents): чистая функция и сквозной поиск без сети."""

import io
import json
import zipfile
from pathlib import Path

import importlib.util
import sys

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "ci_tested_receipt", Path(__file__).resolve().parents[1] / ".github/checks/ci_tested_receipt.py")
module = importlib.util.module_from_spec(_SPEC)
sys.modules["ci_tested_receipt"] = module
_SPEC.loader.exec_module(module)  # до правки логики файла нет: весь модуль красный
decide, decide_push = module.decide, module.decide_push

REPO = "owner/repo"
SHA = "b" * 40


@pytest.fixture(params=["fast", "full"])
def receipt(request):
    return {
        "pr": 123, "head": "a" * 40, "base": "1" * 40, "merge": "f" * 40,
        "env_sha256": "e" * 64, "python": "3.13.12", "runner": "pool",
        "verdict": request.param, "skipped": {"selection": "5" * 64, "collected": ["6"], "tests": ["tests/test_a.py::test_pids"]},
    }


@pytest.fixture
def expected(receipt):
    """Факты push: дерево берётся из git и в квитанцию не входит, остальное сверяется с ней."""
    return {k: v for k, v in receipt.items() if k not in ("merge", "skipped")} | {"tree": "c" * 40, "split_changed": False}


@pytest.fixture
def compared(expected):
    return {k: v for k, v in expected.items() if k not in ("tree", "split_changed")}


def test_matching_receipt_skips(receipt, compared):
    assert decide(json.dumps(receipt).encode(), compared, "success") == "skip"


@pytest.mark.parametrize("field", ["pr", "head", "base", "env_sha256", "python", "runner", "verdict"])
def test_mismatch_runs_full(receipt, compared, field):
    changed = compared | {field: 456 if field == "pr" else "different"}
    assert decide(json.dumps(receipt).encode(), changed, "success") == "full"


@pytest.mark.parametrize("data", [b"", b"{", b"{}", b"[]", b"x" * 65537, b'{"pr": 1, "pr": 1}'])
def test_bad_receipt_runs_full(compared, data):
    assert decide(data, compared, "success") == "full"


def test_extra_missing_and_bad_fields_run_full(receipt, compared):
    broken = [receipt | {"extra": 1}, receipt | {"verdict": "docs-only"}, receipt | {"merge": "zz"},
              receipt | {"skipped": None}, receipt | {"skipped": []}, receipt | {"skipped": {"tests": []}},
              receipt | {"skipped": {"selection": "5", "tests": []}},
              receipt | {"skipped": {"selection": "5", "collected": [], "tests": [1]}},
              receipt | {"skipped": {"selection": "5", "collected": [6], "tests": []}},
              receipt | {"skipped": {"selection": 5, "collected": [], "tests": []}},
              receipt | {"tree": "c" * 40}, receipt | {"workflow": "d" * 40}]
    broken.append({k: v for k, v in receipt.items() if k != "merge"})
    for changed in broken:
        assert decide(json.dumps(changed).encode(), compared, "success") == "full"


def test_unsuccessful_run_runs_full(receipt, compared):
    for status in ("failure", "cancelled", None):
        assert decide(json.dumps(receipt).encode(), compared, status) == "full"


def test_wrong_expected_shape_runs_full(receipt):
    assert decide(json.dumps(receipt).encode(), {"pr": 123}, "success") == "full"


def _zip(data: bytes, name: str = "receipt.json") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, data)
    return buffer.getvalue()


def _good_run(head):
    return {
        "id": 77, "event": "pull_request", "status": "completed", "conclusion": "success", "head_sha": head,
        "path": ".github/workflows/ci.yml", "pull_requests": [{"number": 123}],
        "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
    }


def _good_jobs(pytest_conclusion="success", job_conclusion="success", receipt_conclusion="success"):
    jobs = [{"name": "tested-receipt", "conclusion": receipt_conclusion, "steps": []}] if receipt_conclusion else []
    return {"jobs": jobs + [
        {"name": "tests", "conclusion": job_conclusion, "steps": [
            {"name": "Создать venv", "conclusion": "success"},
            {"name": "pytest", "conclusion": pytest_conclusion},
        ]},
    ]}


class FakeApi:
    """Подменённый клиент: пути -> ответы; неизвестный путь или Exception -> сбой API."""

    def __init__(self, receipt, *, pulls=None, pr=None, runs=None, artifacts=None, blob=None,
                 jobs=None, commit=None):
        head = receipt["head"]
        self.merge = receipt["merge"]
        self.pulls = [{"number": 123, "merged_at": "t", "merge_commit_sha": SHA, "base": {"ref": "main"}}] if pulls is None else pulls
        self.pr = pr or {"number": 123, "head": {"sha": head, "repo": {"full_name": REPO}}, "merge_commit_sha": SHA}
        self.runs = runs if runs is not None else [_good_run(head)]
        self.artifacts = artifacts if artifacts is not None else [{"id": 9, "name": "tested-receipt", "expired": False}]
        self.blob = blob if blob is not None else _zip(json.dumps(receipt).encode())
        self.jobs = jobs if jobs is not None else _good_jobs()
        self.commit = commit if commit is not None else {
            "sha": self.merge, "parents": [{"sha": "1" * 40}, {"sha": head}],
            "commit": {"tree": {"sha": "c" * 40}},
        }
        self.calls = []

    def get_json(self, path):
        self.calls.append(path)
        if isinstance(self.pulls, Exception):
            raise self.pulls
        if path == f"/repos/{REPO}/commits/{SHA}/pulls":
            return self.pulls
        if path == f"/repos/{REPO}/pulls/123":
            return self.pr
        if path.startswith(f"/repos/{REPO}/actions/workflows/ci.yml/runs?"):
            return {"workflow_runs": self.runs}
        if path.startswith(f"/repos/{REPO}/actions/runs/77/artifacts"):
            return {"artifacts": self.artifacts}
        if path.startswith(f"/repos/{REPO}/actions/runs/77/jobs"):
            if isinstance(self.jobs, Exception):
                raise self.jobs
            return self.jobs
        if path == f"/repos/{REPO}/commits/{self.merge}":
            if isinstance(self.commit, Exception):
                raise self.commit
            return self.commit
        raise RuntimeError(path)

    def get_bytes(self, path):
        self.calls.append(path)
        if path == f"/repos/{REPO}/actions/artifacts/9/zip":
            return self.blob
        raise RuntimeError(path)


def test_push_end_to_end_skips_and_names_pr_and_run(receipt, expected):
    api = FakeApi(receipt)
    verdict = decide_push(api, REPO, SHA, expected)
    assert (verdict["decision"], verdict["pr"], verdict["run"]) == ("skip", 123, 77)
    assert verdict["skipped"] == receipt["skipped"]
    assert all(not call.startswith("POST") for call in api.calls)


def test_push_end_to_end_mismatch_runs_full(receipt, expected):
    assert decide_push(FakeApi(receipt), REPO, SHA, expected | {"tree": "0" * 40})["decision"] == "full"


@pytest.mark.parametrize(
    "broken",
    [
        {"pulls": []},
        {"pulls": [{"number": 123, "merged_at": None, "merge_commit_sha": SHA, "base": {"ref": "main"}}]},
        {"pulls": [{"number": 123, "merged_at": "t", "merge_commit_sha": "9" * 40, "base": {"ref": "main"}}]},
        {"pulls": [{"number": 1, "merged_at": "t", "merge_commit_sha": SHA, "base": {"ref": "main"}}] * 2},
        {"pulls": RuntimeError("api down")},
        {"runs": []},
        {"runs": [_good_run("a" * 40) | {"event": "push"}]},
        {"runs": [_good_run("a" * 40) | {"conclusion": "failure"}]},
        {"runs": [_good_run("a" * 40) | {"status": "in_progress"}]},
        {"runs": [_good_run("a" * 40) | {"head_sha": "9" * 40}]},
        {"runs": [_good_run("a" * 40) | {"pull_requests": [{"number": 999}]}]},
        {"runs": [_good_run("a" * 40) | {"head_repository": {"full_name": "fork/repo"}}]},
        {"runs": [_good_run("a" * 40) | {"head_repository": None}]},
        {"runs": [_good_run("a" * 40) | {"path": ".github/workflows/other.yml"}]},
        {"runs": [_good_run("a" * 40) | {"repository": {"full_name": "fork/repo"}}]},
        {"jobs": _good_jobs(pytest_conclusion="skipped")},
        {"jobs": _good_jobs(pytest_conclusion="failure")},
        {"jobs": _good_jobs(pytest_conclusion=None)},
        {"jobs": _good_jobs(job_conclusion="failure")},
        {"jobs": _good_jobs(receipt_conclusion="skipped")},
        {"jobs": _good_jobs(receipt_conclusion="failure")},
        {"jobs": _good_jobs(receipt_conclusion=None)},
        {"jobs": {"jobs": _good_jobs()["jobs"] + [{"name": "tested-receipt", "conclusion": "success", "steps": []}]}},
        {"jobs": {"jobs": [{"name": "guards", "conclusion": "success", "steps": []}]}},
        {"jobs": {"jobs": [{"name": "tests", "conclusion": "success", "steps": []}]}},
        {"jobs": RuntimeError("api down")},
        {"commit": {"sha": "f" * 40, "parents": [{"sha": "1" * 40}], "commit": {"tree": {"sha": "c" * 40}}}},
        {"commit": {"sha": "f" * 40, "parents": [{"sha": "1" * 40}, {"sha": "9" * 40}], "commit": {"tree": {"sha": "c" * 40}}}},
        {"commit": {"sha": "f" * 40, "parents": [{"sha": "1" * 40}, {"sha": "a" * 40}], "commit": {"tree": {"sha": "0" * 40}}}},
        {"commit": {"sha": "f" * 40, "parents": [{"sha": "1" * 40}, {"sha": "a" * 40}]}},
        {"commit": RuntimeError("unknown commit")},
        {"artifacts": []},
        {"artifacts": [{"id": 9, "name": "tested-receipt", "expired": True}]},
        {"blob": b"not a zip"},
        {"blob": _zip(b"{}")},
        {"blob": _zip(b"x" * 70000)},
        {"blob": _zip(b"{}", "other.json")},
    ],
)
def test_push_any_failure_runs_full(receipt, expected, broken):
    assert decide_push(FakeApi(receipt, **broken), REPO, SHA, expected)["decision"] == "full"


def test_push_fork_pr_runs_full(receipt, expected):
    pr = {"number": 123, "head": {"sha": receipt["head"], "repo": {"full_name": "fork/repo"}}, "merge_commit_sha": SHA}
    assert decide_push(FakeApi(receipt, pr=pr), REPO, SHA, expected)["decision"] == "full"


@pytest.mark.parametrize("receipt_base, before", [("1", "2"), ("2", "1"), ("2", "2")])
def test_push_tested_against_another_base_runs_full(receipt, expected, receipt_base, before):
    """Дерево то же, а набор отобран иначе: PR проверяли поверх другой ветки или отставшей базы;
    первый родитель merge-коммита в API — всегда 1111…"""
    api = FakeApi(receipt | {"base": receipt_base * 40})
    assert decide_push(api, REPO, SHA, expected | {"base": before * 40})["decision"] == "full"


def test_push_that_moves_the_split_border_runs_full(receipt, expected):
    """PR отбирает закрытые тесты по границе базы, push — по своей: набор другой при том же дереве."""
    verdict = decide_push(FakeApi(receipt), REPO, SHA, expected | {"split_changed": True})
    assert verdict["decision"] == "full" and "repo-split.conf" in verdict["reason"]


def test_push_skip_needs_tree_from_api_not_from_receipt(receipt, expected):
    """Квитанция с правильным деревом, но коммит merge в API с другим деревом: full."""
    commit = {"sha": receipt["merge"], "parents": [{"sha": "1" * 40}, {"sha": receipt["head"]}],
              "commit": {"tree": {"sha": "0" * 40}}}
    assert decide_push(FakeApi(receipt, commit=commit), REPO, SHA, expected)["decision"] == "full"


def test_push_arbitrary_merge_in_receipt_runs_full(receipt, expected):
    """Квитанция указывает чужой merge (одно-родительский коммит main): full."""
    commit = {"sha": receipt["merge"], "parents": [{"sha": receipt["head"]}],
              "commit": {"tree": {"sha": "c" * 40}}}
    assert decide_push(FakeApi(receipt, commit=commit), REPO, SHA, expected)["decision"] == "full"


def _run_main(monkeypatch, tmp_path, verdict, *, summary_fails=False):
    out, summary = tmp_path / "out", tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(module, "GitHubApi", lambda *a, **k: object())
    monkeypatch.setattr(module, "local_facts", lambda runner: {})
    monkeypatch.setattr(module, "decide_push", lambda *a, **k: verdict)
    real = module._append

    def append(name, text):
        if summary_fails and name == "GITHUB_STEP_SUMMARY":
            raise OSError("disk full")
        real(name, text)

    monkeypatch.setattr(module, "_append", append)
    code = module.main(["check", "--repo", REPO, "--sha", SHA, "--runner", "pool"])
    return code, out.read_text() if out.exists() else ""


def test_summary_oserror_never_leaves_skip_true(monkeypatch, tmp_path):
    verdict = {"decision": "skip", "pr": 123, "run": 77, "skipped": {"selection": "5", "collected": ["6"], "tests": ["tests/test_a.py::test_x[а b]"]}}
    _, output = _run_main(monkeypatch, tmp_path, verdict, summary_fails=True)
    assert "skip=true" not in output


def test_skip_output_is_the_last_write(monkeypatch, tmp_path):
    verdict = {"decision": "skip", "pr": 123, "run": 77, "skipped": {"selection": "5", "collected": ["6"], "tests": ["tests/test_a.py::test_x[а b]"]}}
    code, output = _run_main(monkeypatch, tmp_path, verdict)
    only, skip = output.splitlines()  # имя с пробелом и кириллицей не рвёт строку вывода
    assert code == 0 and skip == "skip=true"
    assert json.loads(only.removeprefix("only=")) == verdict["skipped"] and only.isascii()
    assert (tmp_path / "summary").read_text().count("PR #123") == 1


@pytest.mark.parametrize("border, changed", [("d" * 40, False), ("9" * 40, True)])
def test_local_facts_take_environment_hash_and_python_from_the_workflow_step(monkeypatch, border, changed):
    blobs = {f"{'1' * 40}:{module.SPLIT_CONF}": border, "HEAD^{tree}": "c" * 40}
    monkeypatch.setattr(module, "_git", lambda _cmd, what: blobs.get(what, "d" * 40))
    monkeypatch.setenv("ENV_SHA256", "e" * 64)
    monkeypatch.setenv("ENV_PYTHON", "3.13.12")
    monkeypatch.setenv("VERDICT", "fast")
    monkeypatch.setenv("PUSH_BEFORE", "1" * 40)
    assert module.local_facts("pool") == {
        "tree": "c" * 40, "env_sha256": "e" * 64, "python": "3.13.12", "runner": "pool", "verdict": "fast",
        "base": "1" * 40, "split_changed": changed}


@pytest.mark.parametrize("missing", ["ENV_SHA256", "ENV_PYTHON", "VERDICT", "PUSH_BEFORE"])
def test_missing_step_facts_run_full_and_never_skip(monkeypatch, tmp_path, missing):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setenv("ENV_SHA256", "e" * 64)
    monkeypatch.setenv("ENV_PYTHON", "3.13.12")
    monkeypatch.setenv("VERDICT", "fast")
    monkeypatch.setenv("PUSH_BEFORE", "1" * 40)
    monkeypatch.delenv(missing)
    monkeypatch.setattr(module, "_git", lambda *a: "c" * 40)
    monkeypatch.setattr(module, "GitHubApi", lambda *a, **k: object())
    monkeypatch.setattr(module, "decide_push", lambda *a, **k: {"decision": "skip", "pr": 1, "run": 2, "skipped": {"selection": "5", "collected": ["6"], "tests": []}})
    assert module.main(["check", "--repo", REPO, "--sha", SHA, "--runner", "pool"]) == 0
    assert out.read_text().strip() == "skip=false"


def test_the_script_no_longer_writes_receipts():
    assert not hasattr(module, "environment_hash")
    with pytest.raises(SystemExit):
        module.main(["write", "--out", "x", "--pr", "1", "--head", "a", "--runner", "p"])


def test_full_reason_is_always_printed_in_summary(monkeypatch, tmp_path):
    verdict = {"decision": "full", "pr": None, "run": None, "reason": "tree differs"}
    _, output = _run_main(monkeypatch, tmp_path, verdict)
    assert output.strip() == "skip=false"
    summary = (tmp_path / "summary").read_text()
    assert "tree differs" in summary and "pytest идёт" in summary


def test_script_failure_still_prints_reason_in_summary(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert module.main(["check", "--repo", REPO, "--sha", SHA, "--runner", "pool"]) == 0
    assert "KeyError" in (tmp_path / "summary").read_text()
    assert (tmp_path / "out").read_text().strip() == "skip=false"
