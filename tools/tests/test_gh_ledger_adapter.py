"""Check the private adapter against its portable implementation."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import gh_ledger  # noqa: E402
import gh_ledger_redact as r  # noqa: E402


def test_gh_ledger_reexports_behave_identically():
    assert gh_ledger.redact_cmd(["api", "-XPOST", "repos/o/n"]) == \
        r.redact_cmd(["api", "-XPOST", "repos/o/n"])
    assert gh_ledger.redact_repo_flag(["-R", "own/nm", "pr"]) == \
        r.redact_repo_flag(["-R", "own/nm", "pr"])
    assert gh_ledger.HTTP_VERBS == r.HTTP_VERBS
    assert gh_ledger.OWNER_NAME_RE.pattern == r.OWNER_NAME_RE.pattern


def test_gh_ledger_detect_repo_still_private_adapter(monkeypatch):
    # detect_repo остался в gh_ledger: сначала флаг, затем окружение
    monkeypatch.setattr(gh_ledger, "redact_repo_flag", lambda argv: "nm")
    monkeypatch.delenv("GH_REPO", raising=False)
    assert gh_ledger.detect_repo(["pr"]) == "nm"
