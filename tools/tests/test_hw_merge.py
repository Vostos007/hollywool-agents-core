"""П9: решение о слиянии по машинным свидетелям: CI итогового SHA и квитанция ревью.
Фейковый gh на PATH, репозиторий во временной папке, состояние hw-review во временной папке."""
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import hw_merge  # noqa: E402
import hw_review  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "claude_opus_review_stream.jsonl"
# Доверенный код проверки закрытого манифеста — копия живого кода репозитория: фикстурный
# origin/main получает его как «код main», hw-merge обязан исполнять именно его.
HW_ROOT = TOOLS.parent
TRUSTED_GATE = (HW_ROOT / ".github" / "checks" / "manifest_sha.py").read_text(encoding="utf-8")
TRUSTED_IO = (HW_ROOT / "install" / "manifest_io.py").read_text(encoding="utf-8")
# Гейт main, который после своих импортов импортирует ещё один модуль: если каталог install/
# проверяемого дерева попал в путь импорта, исполнится подложенный PR модуль (ревью круга 2).
PROBE_IMPORT = "\ntry:\n    import zz_head_probe  # noqa: F401\nexcept ImportError:\n    pass\n"
# Гейт, который строит путь импорта от рабочего каталога (так было до prev-rev).
CWD_GATE = TRUSTED_GATE.replace(
    'sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "install"))',
    'sys.path.insert(0, str(pathlib.Path("install").resolve()))')
assert CWD_GATE != TRUSTED_GATE
# «Старый» гейт, который ещё не знает manifest.private.yaml — для сценария первого введения.
OLD_GATE = (
    "import sys, pathlib\n"
    "text = pathlib.Path(\"manifest.yaml\").read_text(encoding=\"utf-8\")\n"
    "if not text.strip():\n"
    "    sys.exit(1)\n"
    "print(\"manifest.yaml: записи есть\")\n"
)


def claude_stream(session, cwd, sha, answer):
    """A genuine run of Claude Code 2.1.332 with the tokens of this invocation and this answer."""
    out = []
    for line in FIXTURE.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event.get("type") == "system":
            event["cwd"] = cwd
            event["original_cwd"] = cwd
            event["session_id"] = session
        elif event.get("type") in ("assistant", "user", "result"):
            event["session_id"] = session
        if event.get("type") == "assistant":
            for block in event["message"].get("content", []):
                if block.get("type") == "text":
                    block["text"] = answer
        if event.get("type") == "result":
            event["result"] = answer
        out.append(json.dumps(event, ensure_ascii=False)
                   .replace("<SESSION>", session).replace("<CWD>", cwd).replace("<HEAD>", sha))
    return "".join(line + "\n" for line in out)


OK, SKIP, PENDING, FAIL = "ok", "skipped", "pending", "failure"


def check(name, status="COMPLETED", conclusion="SUCCESS", rid=1):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
            "workflowName": "ci", "databaseId": rid}


def run_row(rid=1, status="completed", conclusion="success", workflow="ci"):
    """Строка gh run list/view для hw-ci (CI головы PR)."""
    return {"databaseId": rid, "workflowName": workflow, "name": workflow, "status": status,
            "conclusion": conclusion, "attempt": 1,
            "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:10:00Z"}


@pytest.fixture(autouse=True)
def queue_dir(tmp_path, monkeypatch):
    """Настоящую очередь хоста тесты не трогают."""
    monkeypatch.setattr(hw_merge, "QUEUE_DIR", tmp_path / "merge-queue")


class Repo:
    def __init__(self, tmp_path, monkeypatch):
        self.path = tmp_path / "repo"
        self.path.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        (self.path / "f").write_text("1\n")
        (self.path / ".github").mkdir()
        (self.path / ".github" / "merge-gate.toml").write_text('required = ["tests", "guards"]\n')
        self.git("add", ".")
        self.git("commit", "-qm", "init")
        self.main = self.head
        self.git("update-ref", "refs/remotes/origin/main", self.main)
        # «сервер» — сам репо: ls-remote origin refs/heads/main видит ветку main
        self.git("remote", "add", "origin", str(self.path))
        self.git("checkout", "-qb", "feat")
        self.state = tmp_path / "state"
        self.pr = 625
        self.head_json = self.head
        self.rollup = [check("tests"), check("guards"), check("tested-receipt", conclusion="SKIPPED")]
        self.merge_state = "CLEAN"
        self.base = "main"
        self.pr_state = "OPEN"
        self.views_script = []  # ответы полных pr view по номеру (1-й — допуск, дальше попытки)
        self.merge_moves = 0  # столько первых gh pr merge проваливается и двигает серверную main
        self.runs = [run_row(1), run_row(2)]  # CI головы для hw-ci (run list/view)
        self.rollup_later = None
        self.head_later = None  # второй pr view возвращает другой head (круг 2)
        self.bump_main = None  # на втором pr view origin/main переуказывается (круг 2)
        self.bump_server = None  # на втором pr view main на «сервере» переуказывается
        self.merged = []
        self.bindir = tmp_path / "bin"
        self.bindir.mkdir()
        self._fake_gh()
        self.sync()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.path, check=True, capture_output=True,
                              text=True).stdout.strip()

    @property
    def head(self):
        return self.git("rev-parse", "HEAD")

    def commit(self, text, name="f"):
        (self.path / name).write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", text)
        self.head_json = self.head  # gh показывает текущую голову
        self.sync()

    def _fake_gh(self):
        # pr view считает только полные запросы hw-merge (с mergeStateStatus): hw-ci
        # спрашивает только headRefOid и просмотры не сдвигает. views_script задаёт
        # ответ по номеру полного просмотра (1 — допуск, дальше шаги попыток).
        src = f'''#!/usr/bin/env python3
import json, sys
from pathlib import Path
args = sys.argv[1:]
state = Path({str(self.bindir / "gh_state.json")!r})
st = json.loads(state.read_text()) if state.exists() else {{}}
st.setdefault("calls", []).append(args)
st.setdefault("cwd", []).append(str(Path.cwd()))
state.write_text(json.dumps(st))
if args[:2] == ["pr", "view"]:
    full = "mergeStateStatus" in " ".join(args)
    views = sum(1 for c in st["calls"]
                if c[:2] == ["pr", "view"] and "mergeStateStatus" in " ".join(c))
    script = st.get("views_script") or []
    row = script[views - 1] if full and views <= len(script) else {{}}
    rollup = row.get("rollup", st["rollup_later"] if views > 1 and st.get("rollup_later") is not None else st["rollup"])
    head = row.get("head", st["head_later"] if views > 1 and st.get("head_later") else st["head"])
    print(json.dumps({{"headRefOid": head, "baseRefName": st["base"], "statusCheckRollup": rollup,
                       "mergeStateStatus": row.get("merge", st["merge"]),
                       "isDraft": st.get("pr_state") == "DRAFT",
                       "state": row.get("pr_state", st.get("pr_state", "OPEN"))}}))
    if views > 1 and st.get("bump_main"):
        import subprocess as sp
        sp.run(["git", "update-ref", "refs/remotes/origin/main", st["bump_main"]], check=True)
    if views > 1 and st.get("bump_server"):
        import subprocess as sp
        sp.run(["git", "update-ref", "refs/heads/main", st["bump_server"]], check=True)
elif args[:2] == ["pr", "update-branch"]:  # как сервер: вливает main в ветку PR
    import subprocess as sp
    sp.run(["git", "merge", "-q", "--no-edit", "main"], check=True)
    st["head"] = sp.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    state.write_text(json.dumps(st))
elif args[:2] == ["pr", "merge"]:
    import subprocess as sp
    if sp.run(["git", "merge-base", "--is-ancestor", "main", args[-1]]).returncode:
        sys.exit("the head branch is not up to date with the base branch")
    if st.get("merge_moves"):
        st["merge_moves"] -= 1
        state.write_text(json.dumps(st))
        cwd = st["cwd"][-1]
        tree = sp.run(["git", "rev-parse", "main^{{tree}}"], cwd=cwd,
                      capture_output=True, text=True).stdout.strip()
        new = sp.run(["git", "commit-tree", tree, "-p", "main", "-m", "server main moved"],
                     cwd=cwd, capture_output=True, text=True).stdout.strip()
        sp.run(["git", "update-ref", "refs/heads/main", new], cwd=cwd, check=True)
        sys.exit(1)
    sys.exit(0)
elif args[:2] == ["api", "rate_limit"]:
    # реальный gh с --jq .resources.core возвращает сам объект core
    print(json.dumps({{"remaining": 5000, "reset": 0}}))
elif args[:2] == ["run", "list"]:
    if "--workflow" in args:
        print(json.dumps(st.get("history", [])))
    else:
        print(json.dumps(st.get("runs", [])))
elif args[:2] == ["run", "view"]:
    if "--log-failed" in args:
        print(st.get("log", "FAILED step"))
        sys.exit(0)
    row = next((r for r in st.get("runs", []) if str(r["databaseId"]) == args[2]), None)
    if row is None:
        sys.stderr.write("no such run")
        sys.exit(1)
    print(json.dumps(row))
else:
    sys.stderr.write("unexpected gh call")
    sys.exit(1)
'''
        gh = self.bindir / "gh"
        gh.write_text(src)
        gh.chmod(0o755)

    def sync(self):
        (self.bindir / "gh_state.json").write_text(json.dumps(
            {"head": self.head_json, "rollup": self.rollup, "merge": self.merge_state, "base": self.base,
             "pr_state": self.pr_state, "views_script": self.views_script,
             "merge_moves": self.merge_moves, "runs": self.runs,
             "rollup_later": self.rollup_later, "head_later": self.head_later, "bump_main": self.bump_main,
             "bump_server": self.bump_server}))

    def receipt(self, sha, verdict="accept", verdict_text="ПРИНЯТО"):
        answer = (f"ВЕРДИКТ: {verdict_text}\nSHA: {sha}\n" if verdict == "accept"
                  else f"ВЕРДИКТ: {verdict_text}\nSHA: {sha}\n1. `f:1` · **блокирующая** · issue\n")
        data = {"schema": hw_review.SCHEMA, "verdict": verdict, "verdict_text": verdict_text, "sha": sha,
                "answer": answer,
                "thread_id": "t", "journal": "j", "journal_sha256": "x", "brief_sha256": "y",
                "reviewed_at": "2026-11-27T10:00:00+00:00", "approval_policy": "never"}
        hw_review.write_receipt(hw_review.receipt_path(self.state, self.path, sha), data)

    def claude_receipt(self, sha, verdict="accept", verdict_text="ПРИНЯТО", **override):
        """Receipt of hw-review's Claude Opus path (ADR 0006): the Codex fields are absent, the
        `reviewer` object carries the facts hw-merge re-checks, and the durable stream evidence is
        published beside it before the receipt (review712-r2)."""
        if verdict == "accept":
            def_answer = f"ВЕРДИКТ: {verdict_text}\nSHA: {sha}"
        else:
            def_answer = f"ВЕРДИКТ: {verdict_text}\nSHA: {sha}\n1. `f:1` · **блокирующая** · issue"
        answer = override.pop("answer", def_answer)
        reviewer = {"kind": "claude-opus", "family": "claude", "model": "claude-opus-5-5",
                    "requested_model": "opus", "session_id": "00000000-0000-0000-0000-000000000001",
                    "cwd": str(self.path.resolve()), "tools": ["Glob", "Grep", "Read"], "tools_used": ["Read"],
                    "permission_mode": "dontAsk", "claude_code_version": "2.1.332",
                    "author_families": ["gpt"], "num_turns": 2, "stream_sha256": "a" * 64,
                    "diff_base": "b" * 40, "diff_sha256": "c" * 64, "answer": answer}
        whole = override.pop("reviewer", None)  # a reviewer that is not an object at all
        reviewer = whole if whole is not None else {**reviewer, **override}
        data = {"schema": hw_review.SCHEMA, "verdict": verdict, "verdict_text": verdict_text, "sha": sha,
                "answer": answer,
                "brief_sha256": "y", "reviewed_at": "2026-11-30T20:00:00+00:00",
                "reviewer": reviewer}
        receipt_file = hw_review.receipt_path(self.state, self.path, sha)
        if isinstance(reviewer, dict) and "stream_sha256" not in override:
            stream = claude_stream(reviewer.get("session_id"), reviewer.get("cwd"), sha, answer)
            reviewer["stream_sha256"] = hashlib.sha256(stream.encode("utf-8")).hexdigest()
            hw_review.write_evidence(hw_review.evidence_path(receipt_file), stream.encode("utf-8"))
        hw_review.write_receipt(receipt_file, data)

    def commit_all(self, msg="x"):
        """Коммит всех изменений рабочей копии (для фикстур из нескольких файлов)."""
        self.git("add", "-A")
        self.git("commit", "-qm", msg)
        self.head_json = self.head
        self.sync()

    def manifest_on_main(self, *, gate: str = "new", private_file: bool = True,
                         update_branch: bool = True) -> str:
        """Закрытый манифест и доверенный код в origin/main (круг 2). update_branch=False
        оставляет feat на старой базе — merge-base без закрытого файла."""
        p = self.path
        self.git("checkout", "-q", "main")
        (p / ".github" / "checks").mkdir(parents=True, exist_ok=True)
        (p / "install").mkdir(parents=True, exist_ok=True)
        (p / "data").mkdir(parents=True, exist_ok=True)
        (p / ".github" / "checks" / "manifest_sha.py").write_text(
            {"new": TRUSTED_GATE, "old": OLD_GATE, "probe": TRUSTED_GATE + PROBE_IMPORT,
             "cwd": CWD_GATE + PROBE_IMPORT}[gate], encoding="utf-8")
        (p / "install" / "manifest_io.py").write_text(TRUSTED_IO, encoding="utf-8")
        (p / "data" / "thing.txt").write_text("payload\n", encoding="utf-8")
        (p / "models.yaml").write_text("registry\n", encoding="utf-8")
        thing = hashlib.sha256(b"payload\n").hexdigest()
        models = hashlib.sha256(b"registry\n").hexdigest()
        (p / "manifest.yaml").write_text(
            "skills:\n"
            "  - name: pub-thing\n    path: data/thing.txt\n    kind: own\n"
            f'    sha256: "{thing}"\n', encoding="utf-8")
        if private_file:
            (p / "manifest.private.yaml").write_text(
                "orchestration:\n"
                "  - name: model-registry-data\n    path: models.yaml\n    kind: own\n"
                f'    sha256: "{models}"\n', encoding="utf-8")
        self.commit_all("manifest on main")
        sha = self.head
        self.git("update-ref", "refs/remotes/origin/main", sha)
        self.git("checkout", "-q", "feat")
        if update_branch:
            self.git("merge", "-q", "--ff-only", "main")
        self.head_json = self.head
        self.sync()
        return sha

    def main_change(self, text="main change\n"):
        """Коммит в main, опубликованный как origin/main; возвращает его SHA, ветка feat снова текущая."""
        self.git("checkout", "-q", "main")
        self.commit(text, name="g")
        sha = self.head
        self.git("update-ref", "refs/remotes/origin/main", sha)
        self.git("checkout", "-q", "feat")
        return sha

    def decide(self, override=None, apply=False):
        self.head_json = self.head
        self.sync()
        return hw_merge.decide(self.path, self.pr, state_dir=self.state,
                               rollup=[hw_merge.check_state(r) for r in self.rollup],
                               head=self.head_json, merge_state=self.merge_state, override=override,
                               apply=apply)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
    repo = Repo(tmp_path, monkeypatch)
    monkeypatch.setenv("HW_REVIEW_STATE", str(repo.state))  # CLI не трогает настоящее состояние
    return repo


class TestCi:
    def test_all_success_or_skipped_with_required_names_present(self, repo):
        repo.commit("2\n")
        d = repo.decide()
        assert d.ci.ok and d.ci.reasons == []
        assert d.ci.states == {"tests": OK, "guards": OK, "tested-receipt": SKIP}

    @pytest.mark.parametrize("skipped", ["tests", "guards"])
    def test_required_check_skipped_blocks(self, repo, skipped):
        """Ревью astra 13.12: обязательная проверка SKIPPED (форк, ветка hh/*) — тестов не было,
        ворота не допускают; необязательная SKIPPED (tested-receipt) по-прежнему не мешает."""
        repo.commit("2\n")
        other = "guards" if skipped == "tests" else "tests"
        repo.rollup = [check(skipped, conclusion="SKIPPED"), check(other)]
        d = repo.decide()
        assert not d.ci.ok
        assert any(skipped in r and "SKIPPED" in r for r in d.ci.reasons)

    def test_required_skipped_then_success_rerun_still_blocks(self, repo):
        """Ревью #847: повтор одного имени — худшее состояние; SKIPPED и SUCCESS вместе — отказ."""
        repo.commit("2\n")
        repo.rollup = [check("tests", conclusion="SKIPPED", rid=1), check("tests", rid=2), check("guards")]
        assert not repo.decide().ci.ok

    @pytest.mark.parametrize("row", [
        check("tests", status="IN_PROGRESS", conclusion=""),
        check("tests", status="QUEUED", conclusion=""),
    ])
    def test_pending_check_blocks(self, repo, row):
        repo.rollup = [row, check("guards")]
        d = repo.decide()
        assert not d.ci.ok and any("tests" in r and "PENDING" in r for r in d.ci.reasons)

    @pytest.mark.parametrize("conclusion", ["FAILURE", "CANCELLED", "TIMED_OUT", "STARTUP_FAILURE", "NEUTRAL", "ACTION_REQUIRED"])
    def test_failure_or_cancelled_blocks(self, repo, conclusion):
        repo.rollup = [check("tests", conclusion=conclusion), check("guards")]
        d = repo.decide()
        assert not d.ci.ok and any(conclusion in r for r in d.ci.reasons)

    def test_missing_required_check_blocks(self, repo):
        repo.rollup = [check("tests")]
        d = repo.decide()
        assert not d.ci.ok and any("guards" in r and "нет" in r for r in d.ci.reasons)

    def test_empty_rollup_blocks(self, repo):
        repo.rollup = []
        d = repo.decide()
        assert not d.ci.ok and len(d.ci.reasons) == 2

    def test_required_names_come_from_the_repo_config(self, repo):
        (repo.path / ".github" / "merge-gate.toml").write_text('required = ["tests"]\n')
        repo.rollup = [check("tests")]
        assert repo.decide().ci.ok
        assert hw_merge.load_required(repo.path) == ["tests"]

    def test_missing_or_broken_config_blocks(self, repo):
        (repo.path / ".github" / "merge-gate.toml").unlink()
        d = repo.decide()
        assert not d.ci.ok and any("merge-gate.toml" in r for r in d.ci.reasons)

    def test_status_context_is_understood(self, repo):
        repo.rollup = [check("tests"), {"__typename": "StatusContext", "context": "guards", "state": "SUCCESS"}]
        assert repo.decide().ci.ok
        repo.rollup = [check("tests"), {"__typename": "StatusContext", "context": "guards", "state": "ERROR"}]
        assert not repo.decide().ci.ok

    def test_pr_without_ci_is_still_judged_on_rollup_only(self, repo):
        """mergeStateStatus только печатается, решение — по проверкам."""
        repo.merge_state = "UNSTABLE"
        assert repo.decide().ci.ok


class TestReview:
    def _reviewed_on_branch_tip(self, repo):
        repo.commit("2\n")
        repo.receipt(repo.head)
        return repo.head

    def test_accept_receipt_for_head(self, repo):
        sha = self._reviewed_on_branch_tip(repo)
        d = repo.decide()
        assert d.review.ok and d.review.basis == {"kind": "head", "sha": sha}
        assert d.allowed and d.reasons == []

    def test_no_receipt_blocks(self, repo):
        repo.commit("2\n")
        d = repo.decide()
        assert not d.review.ok and not d.allowed and any("квитанци" in r for r in d.review.reasons)

    def test_return_receipt_for_head_blocks(self, repo):
        repo.commit("2\n")
        repo.receipt(repo.head, verdict="return")
        d = repo.decide()
        assert not d.review.ok and any("ВОЗВРАТ" in r for r in d.review.reasons)

    def test_mechanical_merge_of_main_after_review_is_accepted(self, repo):
        """#625: ревью на 300ab317, слита голова 93137a71 — merge origin/main без правок."""
        reviewed = self._reviewed_on_branch_tip(repo)
        new_main = repo.main_change()
        repo.git("merge", "-q", "--no-edit", "-m", "Merge origin/main", new_main)
        assert repo.git("rev-list", "--parents", "-n1", "HEAD").count(" ") == 2
        d = repo.decide()
        assert d.review.ok and d.review.basis == {"kind": "merge-tree", "sha": reviewed}
        assert d.allowed

    def test_manual_edit_after_merge_is_not_accepted(self, repo):
        self._reviewed_on_branch_tip(repo)
        new_main = repo.main_change()
        repo.git("merge", "-q", "--no-edit", new_main)
        repo.commit("hand fix\n")
        d = repo.decide()
        assert not d.review.ok and not d.allowed

    def test_merge_head_uses_its_second_parent_not_a_moved_origin_main(self, repo):
        reviewed = self._reviewed_on_branch_tip(repo)
        new_main = repo.main_change()
        repo.git("merge", "-q", "--no-edit", new_main)
        # origin/main ушёл вперёд после слияния: для головы-слияния берётся второй родитель
        repo.main_change("main later\n")
        d = repo.decide()
        assert d.review.ok and d.review.basis == {"kind": "merge-tree", "sha": reviewed}

    def test_missing_origin_main_blocks_merge_tree_basis(self, repo):
        self._reviewed_on_branch_tip(repo)
        new_main = repo.main_change()
        repo.git("merge", "-q", "--no-edit", new_main)
        repo.git("update-ref", "-d", "refs/remotes/origin/main")
        d = repo.decide()
        assert not d.review.ok and any("origin/main" in r for r in d.review.reasons)

    def test_side_branch_merged_no_ff_after_review_is_not_accepted(self, repo):
        """Находка Codex r1: боковая ветка от ревьюированного R с правкой, влитая --no-ff,
        давала дерево, равное merge-tree R <второй родитель>."""
        reviewed = self._reviewed_on_branch_tip(repo)
        repo.git("checkout", "-qb", "side")
        repo.commit("unreviewed\n", name="evil")
        side = repo.head
        repo.git("checkout", "-q", "feat")
        repo.git("merge", "-q", "--no-ff", "--no-edit", side)
        d = repo.decide()
        assert not d.review.ok and not d.allowed
        assert any("не входит в origin/main" in r for r in d.review.reasons)
        assert reviewed != repo.head

    def test_non_merge_head_after_review_is_not_accepted(self, repo):
        self._reviewed_on_branch_tip(repo)
        repo.commit("3\n")
        d = repo.decide()
        assert not d.review.ok

    def test_unrelated_receipt_is_not_a_basis(self, repo):
        repo.commit("2\n")
        repo.receipt("0" * 40)
        assert not repo.decide().review.ok


class TestOverride:
    def _two_returns(self, repo):
        repo.commit("2\n")
        repo.receipt(repo.head, verdict="return")
        repo.commit("3\n")
        repo.receipt(repo.head, verdict="return")

    def _override_folder(self, repo):
        return hw_review.receipt_path(repo.state, repo.path, repo.head).parent

    def test_override_decision_allows_and_records_reason_without_receipt(self, repo):
        """review184: decide() больше не пишет квитанцию обхода — её пишет только
        путь --apply после окончательного решения."""
        self._two_returns(repo)
        d0 = repo.decide()
        assert not d0.allowed
        d = repo.decide(override="второй ВОЗВРАТ, блокеров нет")
        assert d.allowed and d.overrides and "второй ВОЗВРАТ" in d.overrides[0]
        assert d.override_reason == "второй ВОЗВРАТ, блокеров нет"
        assert not list(self._override_folder(repo).glob("*.override.json"))

    def test_observe_never_writes_the_override_receipt(self, repo, capsys):
        self._two_returns(repo)
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625",
                            "--override", "второй ВОЗВРАТ, блокеров нет"])
        out = capsys.readouterr().out
        assert rc == 0 and "можно слить" in out and "OVERRIDE" in out
        calls = json.loads((repo.bindir / "gh_state.json").read_text())["calls"]
        assert [c[:2] for c in calls] == [["pr", "view"]]
        assert not list(self._override_folder(repo).glob("*.override.json"))

    def test_apply_writes_the_override_receipt_after_the_final_decision(self, repo, capsys):
        self._two_returns(repo)
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply",
                            "--override", "второй ВОЗВРАТ, блокеров нет"])
        out = capsys.readouterr().out
        assert rc == 0 and "можно слить" in out
        path = hw_review.receipt_path(repo.state, repo.path, repo.head).with_name(
            repo.head + ".override.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["reason"] == "второй ВОЗВРАТ, блокеров нет" and data["schema"] == hw_review.SCHEMA
        assert data["sha"] == repo.head and data["pr"] == 625
        assert data["reviewed_at"].endswith("+00:00")
        assert os.stat(path).st_mode & 0o777 == 0o600
        calls = json.loads((repo.bindir / "gh_state.json").read_text())["calls"]
        assert calls[-1][:2] == ["pr", "merge"] and "--squash" in calls[-1]

    def test_apply_stopped_by_red_recheck_writes_no_override_receipt(self, repo):
        """review184: квитанция обхода пишется только после окончательного решения;
        если перед слиянием CI покраснел, решения нет и квитанции нет."""
        self._two_returns(repo)
        repo.rollup_later = [check("tests", conclusion="FAILURE"), check("guards")]
        repo.sync()
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply",
                              "--override", "x"]) == 1
        assert not list(self._override_folder(repo).glob("*.override.json"))

    def test_return_on_parent_branch_head_in_a_stack_is_not_counted(self, repo):
        """review184: считались ВОЗВРАТ на любом предке головы — история базы и голова
        родительской ветки в стопке. Теперь ветка = origin/main..head (база — как её
        знает merge_base_for_head): ВОЗВРАТ родителя вне ветки не открывает override."""
        repo.commit("2\n")
        repo.receipt(repo.head, verdict="return")
        parent = repo.head
        repo.git("checkout", "-qb", "feat2")
        repo.commit("3\n")
        repo.receipt(repo.head, verdict="return")
        repo.git("checkout", "-q", "main")
        repo.git("merge", "-q", "--no-ff", "-m", "Merge parent", parent)
        repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
        repo.git("checkout", "-q", "feat2")
        d = repo.decide(override="x")
        assert not d.allowed and not d.overrides
        assert any("ВОЗВРАТ 1" in r for r in d.reasons)

    def test_return_on_first_parent_already_in_main_is_not_counted(self, repo):
        """Находка Codex на #647: голова — слияние старого main (второй родитель) в ветку,
        чей первый родитель уже влит в origin/main. Диапазон от второго родителя захватывал
        первого родителя; ветка — строго origin/main..head, его ВОЗВРАТ не засчитывается."""
        m0 = repo.head
        repo.git("checkout", "-qb", "feat3")
        repo.commit("feat\n", name="feat_file")
        f1 = repo.head
        repo.receipt(f1, verdict="return")
        repo.git("checkout", "-q", "main")
        repo.git("reset", "-q", "--hard", m0)
        repo.commit("main side\n", name="main_file")
        m1 = repo.head
        repo.git("merge", "-q", "--no-ff", "-m", "merge feat3", f1)
        repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
        repo.git("checkout", "-q", "feat3")
        repo.git("merge", "-q", "--no-ff", "-m", "merge old main", m1)
        repo.receipt(repo.head, verdict="return")
        receipts = [{"sha": repo.head, "verdict": "return"}, {"sha": f1, "verdict": "return"}]
        assert hw_merge.count_returns(repo.path, repo.head, receipts) == 1
        d = repo.decide(override="x")
        assert not d.allowed and not d.overrides
        assert any("ВОЗВРАТ 1" in r for r in d.reasons)

    def test_side_branch_second_parent_outside_main_opens_no_override(self, repo):
        """Второй возврат Codex на #647: голова — слияние боковой ветки, не входящей в
        origin/main; ВОЗВРАТ на голове и на втором родителе не открывают override."""
        m0 = repo.head
        repo.git("update-ref", "refs/remotes/origin/main", m0)
        repo.git("checkout", "-qb", "side")
        repo.commit("side\n", name="side_file")
        side = repo.head
        repo.receipt(side, verdict="return")
        repo.git("checkout", "-q", "-B", "feat4", m0)
        repo.commit("feat\n", name="feat_file")
        repo.git("merge", "-q", "--no-ff", "-m", "merge side", side)
        repo.receipt(repo.head, verdict="return")
        receipts = [{"sha": repo.head, "verdict": "return"}, {"sha": side, "verdict": "return"}]
        assert hw_merge.count_returns(repo.path, repo.head, receipts) == 0
        d = repo.decide(override="x")
        assert not d.allowed and not d.overrides

    def test_override_does_not_hide_red_ci(self, repo):
        self._two_returns(repo)
        repo.rollup = [check("tests", conclusion="FAILURE"), check("guards")]
        d = repo.decide(override="x")
        assert not d.allowed and not d.overrides

    def test_override_without_reviews_is_refused(self, repo):
        """Находка Codex r1: override при нуле ревью разрешал слияние."""
        repo.commit("2\n")
        d = repo.decide(override="x")
        assert not d.allowed and not d.overrides and any("второго ВОЗВРАТ" in r for r in d.reasons)

    def test_override_after_one_return_is_refused(self, repo):
        repo.commit("2\n")
        repo.receipt(repo.head, verdict="return")
        d = repo.decide(override="x")
        assert not d.allowed and not d.overrides

    def test_returns_of_another_branch_do_not_count(self, repo):
        repo.commit("2\n")
        repo.receipt(repo.head, verdict="return")
        repo.receipt("0" * 40, verdict="return")
        d = repo.decide(override="x")
        assert not d.allowed and not d.overrides

    def test_empty_override_reason_is_refused(self, repo):
        self._two_returns(repo)
        d = repo.decide(override="  ")
        assert not d.allowed and not d.overrides


class TestCli:
    def test_observe_by_default_prints_verdict_and_never_merges(self, repo, capsys):
        repo.commit("2\n")
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625"])
        out = capsys.readouterr().out
        assert rc == 1 and "нельзя" in out and any("квитанци" in x for x in out.splitlines())
        calls = json.loads((repo.bindir / "gh_state.json").read_text())["calls"]
        assert [c[:2] for c in calls] == [["pr", "view"]]
        assert "statusCheckRollup" in " ".join(calls[0]) and "mergeStateStatus" in " ".join(calls[0])

    def test_apply_merges_squash_with_match_head_commit(self, repo, capsys, monkeypatch, tmp_path):
        repo.commit("2\n")
        repo.receipt(repo.head)
        other = tmp_path / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=other, check=True)
        monkeypatch.chdir(other)
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply"])
        out = capsys.readouterr().out
        assert rc == 0 and "можно слить" in out
        observed = json.loads((repo.bindir / "gh_state.json").read_text())
        assert observed["cwd"] == [str(repo.path)] * 3
        calls = observed["calls"]
        assert calls[-1][:2] == ["pr", "merge"] and "--squash" in calls[-1]
        assert calls[-1][-2:] == ["--match-head-commit", repo.head]
        assert [c[:2] for c in calls] == [["pr", "view"], ["pr", "view"], ["pr", "merge"]]

    def test_pr_into_another_branch_is_refused(self, repo, capsys):
        """Находка Codex r2: перенос ревью по истории origin/main неверен для PR в release."""
        repo.commit("2\n")
        repo.receipt(repo.head)
        repo.base = "release"
        repo.sync()
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply"]) == 1
        out = capsys.readouterr().out
        assert "release" in out
        calls = json.loads((repo.bindir / "gh_state.json").read_text())["calls"]
        assert [c[:2] for c in calls] == [["pr", "view"]]

    def test_ci_turning_red_before_merge_stops_apply(self, repo, capsys):
        """Находка Codex r2: CI того же SHA покраснел после первого взгляда."""
        repo.commit("2\n")
        repo.receipt(repo.head)
        repo.rollup_later = [check("tests", conclusion="FAILURE"), check("guards")]
        repo.sync()
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply"]) == 1
        out = capsys.readouterr().out
        assert "перед слиянием" in out and "tests" in out
        calls = json.loads((repo.bindir / "gh_state.json").read_text())["calls"]
        assert [c[:2] for c in calls] == [["pr", "view"], ["pr", "view"]]

    def test_apply_without_permission_does_not_merge(self, repo, capsys):
        repo.commit("2\n")
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply"]) == 1
        calls = json.loads((repo.bindir / "gh_state.json").read_text())["calls"]
        assert [c[:2] for c in calls] == [["pr", "view"]]

    def test_allowed_output_names_the_basis(self, repo, capsys):
        repo.commit("2\n")
        repo.receipt(repo.head)
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625"])
        out = capsys.readouterr().out
        assert rc == 0 and repo.head in out and "ПРИНЯТО" in out and "override" not in out


class TestClaudeOpusReceipts:
    """Ticket 08 prerequisite (ADR 0003, ADR 0006): a receipt with a `reviewer` object from the
    Claude Opus path of hw-review counts in every rule above; a tampered one is reported and
    counts neither for nor against the merge; the Codex receipts are untouched."""

    def test_accept_on_head_allows_and_names_the_reviewer(self, repo, capsys):
        repo.commit("2\n")
        repo.claude_receipt(repo.head)
        d = repo.decide()
        assert d.review.ok and d.review.basis == {"kind": "head", "sha": repo.head}
        assert d.review.reviewer == "claude-opus" and d.allowed and d.notes == []
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625"]) == 0
        out = capsys.readouterr().out
        assert "claude-opus" in out and repo.head in out and "не засчитано" not in out

    def test_accept_on_ancestor_with_a_mechanical_merge_of_main_allows(self, repo):
        repo.commit("2\n")
        reviewed = repo.head
        repo.claude_receipt(reviewed)
        repo.git("merge", "-q", "--no-edit", "-m", "Merge origin/main", repo.main_change())
        d = repo.decide()
        assert d.review.ok and d.review.basis == {"kind": "merge-tree", "sha": reviewed}
        assert d.review.reviewer == "claude-opus" and d.allowed

    def test_manual_edit_after_the_review_is_not_accepted(self, repo):
        repo.commit("2\n")
        repo.claude_receipt(repo.head)
        repo.git("merge", "-q", "--no-edit", repo.main_change())
        repo.commit("hand fix\n")
        d = repo.decide()
        assert not d.review.ok and not d.allowed

    def test_return_on_head_blocks(self, repo):
        repo.commit("2\n")
        repo.claude_receipt(repo.head, verdict="return")
        d = repo.decide()
        assert not d.review.ok and any("ВОЗВРАТ" in r for r in d.review.reasons)

    def test_returns_count_for_the_override_rule(self, repo):
        repo.commit("2\n")
        repo.claude_receipt(repo.head, verdict="return")
        repo.commit("3\n")
        repo.claude_receipt(repo.head, verdict="return")
        d = repo.decide(override="второй ВОЗВРАТ, блокеров нет")
        assert d.allowed and d.overrides

    @pytest.mark.parametrize("override", [
        {"author_families": ["claude"]},
        {"author_families": ["gpt", "claude"]},
        {"author_families": []},
        {"tools": ["Glob", "Grep", "Read", "Bash"]},
        {"tools_used": ["Bash"]},
        {"permission_mode": "bypassPermissions"},
        {"model": "claude-sonnet-5-5"},
        {"model": "gpt-6.2-sol"},
        {"session_id": "x"},
        {"num_turns": 0},
    ], ids=lambda d: ",".join(d))
    def test_a_tampered_fact_is_not_a_basis_and_is_reported(self, repo, override, capsys):
        repo.commit("2\n")
        repo.claude_receipt(repo.head, **override)
        d = repo.decide()
        assert not d.review.ok and not d.allowed
        assert len(d.notes) == 1 and next(iter(override)) in d.notes[0] and repo.head in d.notes[0]
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625"]) == 1
        out = capsys.readouterr().out
        assert "не засчитано" in out and next(iter(override)) in out

    def test_a_missing_fact_is_reported(self, repo):
        repo.commit("2\n")
        data = {"schema": hw_review.SCHEMA, "verdict": "accept", "sha": repo.head, "reviewer": {"kind": "claude-opus"}}
        hw_review.write_receipt(hw_review.receipt_path(repo.state, repo.path, repo.head), data)
        d = repo.decide()
        assert not d.allowed and len(d.notes) == 1 and "reviewer" in d.notes[0]

    @pytest.mark.parametrize("reviewer", ["claude-opus", [], 1])
    def test_a_reviewer_that_is_not_an_object_is_reported(self, repo, reviewer):
        repo.commit("2\n")
        repo.claude_receipt(repo.head, reviewer=reviewer)
        d = repo.decide()
        assert not d.allowed and len(d.notes) == 1

    def test_a_malformed_return_does_not_block_and_is_reported(self, repo):
        """A file that is not a valid receipt is evidence of nothing: it neither opens the gate
        nor holds it; the decision output names it."""
        repo.commit("2\n")
        repo.claude_receipt(repo.head, verdict="return", author_families=["claude"])
        d = repo.decide()
        assert not d.allowed and len(d.notes) == 1  # no valid accept: still not allowed
        assert any("квитанци" in r for r in d.review.reasons)

    def test_an_invalid_file_beside_a_valid_accept_does_not_block(self, repo):
        repo.commit("2\n")
        repo.claude_receipt(repo.head)
        repo.claude_receipt("0" * 40, model="opus")
        d = repo.decide()
        assert d.allowed and len(d.notes) == 1 and "model" in d.notes[0]

    def test_codex_and_claude_receipts_follow_the_same_rules(self, repo):
        """One file per sha, so the two kinds never share a head; across heads each kind is a
        receipt like any other: a Codex ВОЗВРАТ on an ancestor does not hold a Claude Opus accept
        on the head, and a Claude Opus ВОЗВРАТ on the head holds the gate even when a Codex accept
        exists for an ancestor that manual edits left behind."""
        repo.commit("2\n")
        reviewed = repo.head
        repo.receipt(reviewed, verdict="return")
        repo.commit("3\n")
        repo.claude_receipt(repo.head)
        assert repo.decide().allowed
        repo.commit("4\n")
        repo.receipt(reviewed)
        repo.claude_receipt(repo.head, verdict="return")
        d = repo.decide()
        assert not d.allowed and any("ВОЗВРАТ" in r for r in d.review.reasons)

    def test_output_names_the_reviewer_of_the_merge_tree_basis(self, repo, capsys):
        repo.commit("2\n")
        reviewed = repo.head
        repo.claude_receipt(reviewed)
        new_main = repo.main_change()
        repo.git("merge", "-q", "--no-edit", new_main)
        repo.head_json = repo.head  # what gh shows for the PR
        repo.sync()
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625"]) == 0
        out = capsys.readouterr().out
        assert "claude-opus" in out and reviewed in out


class TestWaveCReview:
    def test_wave_c_acceptance_carries_to_a_mechanical_merge_of_main(self, repo):
        """#866.5: квитанция Wave C (с review_context) раньше не переносилась даже на механическое
        слияние main и сгорала от «Update branch». Теперь переносится через механические слияния
        main; своя правка — как раньше, квитанции нет."""
        repo.commit("2\n")
        repo.claude_receipt(repo.head)
        path = hw_review.receipt_path(repo.state, repo.path, repo.head)
        receipt = hw_review.load_receipt(path)
        receipt.update(review_context=hw_review.review_context(repo.path, repo.head, author_families=["gpt"]),
                       reviewed_cwd=str(repo.path), repo_common_dir=hw_review.git_common_dir(repo.path))
        hw_review.write_receipt(path, receipt)
        assert repo.decide().allowed
        repo.main_change()
        repo.git("merge", "--no-edit", "origin/main")
        d = repo.decide()
        assert d.allowed and d.review.basis["kind"] == "main-merges" and d.review.basis["sha"] == receipt["sha"]
        repo.commit("hand fix\n")
        assert not repo.decide().allowed

    def test_explicit_context_cannot_be_opened_by_a_legacy_declaration(self, repo, capsys):
        repo.commit("2\n")
        repo.claude_receipt(repo.head)
        assert repo.decide().allowed
        assert hw_merge.main(["--repo", str(repo.path), "--pr", str(repo.pr),
                              "--author-family", "claude", "--review-risk", "security"]) == 1
        assert "не подтверждены указанные авторы и риск" in capsys.readouterr().out


class TestUpdateBranchCarry:
    """#866.5: квитанция ревью не сгорает от «Update branch» (merge-коммита main в ветку), пока
    от head до R по первым родителям только механические слияния main (дерево = merge-tree
    родителей). Своя правка, правка внутри слияния, смена подмодуля или ВОЗВРАТ — не переносится."""

    def _reviewed(self, repo, verdict="accept"):
        """Современная квитанция (с review_context — именно такие теперь пишет hw-review) на
        текущем head ветки; возвращает ревьюированный SHA."""
        repo.commit("2\n")
        return self._receipt(repo, repo.head, verdict)

    def _receipt(self, repo, reviewed, verdict="accept"):
        repo.claude_receipt(reviewed, verdict=verdict)
        path = hw_review.receipt_path(repo.state, repo.path, reviewed)
        receipt = hw_review.load_receipt(path)
        receipt.update(review_context=hw_review.review_context(repo.path, reviewed, author_families=["gpt"]),
                       reviewed_cwd=str(repo.path), repo_common_dir=hw_review.git_common_dir(repo.path))
        hw_review.write_receipt(path, receipt)
        return reviewed

    def test_owner_exception_is_not_carried_to_another_sha(self, repo, monkeypatch):
        """Решение владельца — на один точный коммит: слияние main даёт другой SHA, и квитанция
        с исключением на него не переносится; обычная — переносится."""
        monkeypatch.setattr(hw_merge, "_mechanical_main_merges", lambda *a: True)
        usual = {"sha": "a" * 40, "verdict": "accept", "review_context": {}, "reviewer": {"kind": "sol-pi"}}
        excepted = {**usual, "review_context": {"owner_exception": {"sha": "a" * 40}}}
        assert hw_merge._carried_review(repo.path, "b" * 40, [excepted]) is None
        assert hw_merge._carried_review(repo.path, "b" * 40, [excepted, usual]).ok

    def test_accept_on_r_carries_over_a_clean_update_branch_merge(self, repo, capsys):
        reviewed = self._reviewed(repo)
        repo.main_change()
        repo.git("merge", "-q", "--no-edit", "origin/main")
        d = repo.decide()
        assert d.allowed and d.review.ok
        assert d.review.basis["kind"] == "main-merges" and d.review.basis["sha"] == reviewed
        assert d.review.reviewer == "claude-opus"
        repo.head_json = repo.head
        repo.sync()
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625"]) == 0
        out = capsys.readouterr().out
        assert f"ревью перенесено с {reviewed} на {repo.head}" in out
        assert "после него только механические слияния main" in out and "claude-opus" in out

    def test_second_update_branch_merge_still_carries(self, repo):
        """Круг из issue: пока шло повторное ревью, main ушёл вперёд и Update branch нажали снова —
        второй merge-коммит main — перенос тот же."""
        reviewed = self._reviewed(repo)
        repo.main_change()
        repo.git("merge", "-q", "--no-edit", "origin/main")
        repo.main_change("main later\n")
        repo.git("merge", "-q", "--no-edit", "origin/main")
        d = repo.decide()
        assert d.allowed and d.review.basis["kind"] == "main-merges" and d.review.basis["sha"] == reviewed

    def test_own_commit_after_the_merge_is_not_carried(self, repo):
        reviewed = self._reviewed(repo)
        repo.main_change()
        repo.git("merge", "-q", "--no-edit", "origin/main")
        repo.commit("3\n")
        d = repo.decide()
        assert not d.allowed and not d.review.ok and d.review.basis is None

    def test_conflict_resolution_changing_the_own_diff_is_not_carried(self, repo):
        """Update branch с конфликтом, решённым вручную: второй родитель в origin/main, но
        merge-tree родителей конфликтует — слияние не механическое, квитанции нет."""
        reviewed = self._reviewed(repo)
        repo.git("checkout", "-q", "main")
        (repo.path / "f").write_text("main edit\n")
        repo.git("add", "f")
        repo.git("commit", "-qm", "main edits the reviewed line")
        repo.git("update-ref", "refs/remotes/origin/main", repo.head)
        repo.git("checkout", "-q", "feat")
        subprocess.run(["git", "merge", "--no-edit", "origin/main"], cwd=repo.path,
                       capture_output=True, text=True)
        (repo.path / "f").write_text("resolved\n")  # конфликт решён правкой — дифф уже не тот
        repo.git("add", "f")
        repo.git("commit", "-qm", "resolve")
        assert not hw_merge._mechanical_main_merges(repo.path, reviewed, repo.head)
        d = repo.decide()
        assert not d.allowed and not d.review.ok and d.review.basis is None

    def test_edit_moved_to_another_block_inside_the_main_merge_is_not_carried(self, repo):
        """Находка Codex на #870 в точности: два блока с одинаковым контекстом, ревьюированная
        правка в первом, а слияние main переносит её во второй. patch-id без номеров строк
        совпал бы (перенос был бы ложным); дерево слияния не равно merge-tree родителей."""
        block = "1\n2\n3\n4\n5\n6\n"
        repo.git("checkout", "-q", "main")
        repo.commit("def a():\n" + block + "def b():\n" + block, name="h")
        repo.git("update-ref", "refs/remotes/origin/main", repo.head)
        repo.git("checkout", "-q", "feat")
        repo.git("merge", "-q", "--ff-only", "origin/main")
        new = "1\n2\n3\nNEW\n4\n5\n6\n"
        repo.commit("def a():\n" + new + "def b():\n" + block, name="h")
        reviewed = self._receipt(repo, repo.head)
        repo.main_change()
        repo.git("merge", "-q", "--no-commit", "origin/main")
        (repo.path / "h").write_text("def a():\n" + block + "def b():\n" + new)
        repo.git("add", "h")
        repo.git("commit", "-qm", "Merge origin/main")
        assert not hw_merge._mechanical_main_merges(repo.path, reviewed, repo.head)
        d = repo.decide()
        assert not d.allowed and not d.review.ok and d.review.basis is None

    def test_edit_hidden_inside_the_main_merge_is_not_carried(self, repo):
        """Находка Codex на #870: patch-id не видит номера строк, правку можно перенести в другую
        функцию. Здесь правка спрятана прямо в merge-коммит main — дерево ≠ merge-tree."""
        reviewed = self._reviewed(repo)
        repo.main_change()
        repo.git("merge", "-q", "--no-commit", "origin/main")
        (repo.path / "other.py").write_text("def g():\n    return 2\n")
        repo.git("add", "other.py")
        repo.git("commit", "-qm", "Merge origin/main")
        assert not hw_merge._mechanical_main_merges(repo.path, reviewed, repo.head)
        d = repo.decide()
        assert not d.allowed and not d.review.ok and d.review.basis is None

    def test_gitlink_change_inside_the_main_merge_is_not_carried(self, repo):
        """Находка Codex на #870: diff.ignoreSubmodules=all прятал смену gitlink. Деревья
        сравниваются целиком, конфигурация diff не участвует."""
        reviewed = self._reviewed(repo)
        repo.git("config", "diff.ignoreSubmodules", "all")
        repo.main_change()
        repo.git("merge", "-q", "--no-commit", "origin/main")
        repo.git("update-index", "--add", "--cacheinfo", f"160000,{reviewed},vendored")
        repo.git("commit", "-qm", "Merge origin/main")
        assert not hw_merge._mechanical_main_merges(repo.path, reviewed, repo.head)
        d = repo.decide()
        assert not d.allowed and not d.review.ok and d.review.basis is None

    def test_a_tag_named_origin_main_does_not_open_the_gate(self, repo):
        """Codex, круг 2 на #870: короткое имя origin/main git разрешает сначала как тег. Тег на
        непросмотренный коммит X делал слияние X «слиянием main» и переносил квитанцию."""
        reviewed = self._reviewed(repo)
        repo.git("checkout", "-q", "-b", "side", repo.main)
        repo.commit("unreviewed\n", name="x")
        repo.git("tag", "origin/main", repo.head)
        repo.git("checkout", "-q", "feat")
        repo.git("merge", "-q", "--no-edit", "side")
        assert not hw_merge._mechanical_main_merges(repo.path, reviewed, repo.head)
        d = repo.decide()
        assert not d.allowed and not d.review.ok and d.review.basis is None

    def test_a_tag_with_the_full_remote_name_does_not_stand_in_for_main(self, repo):
        """Codex, круг 3 на #870: без refs/remotes/origin/main rev-parse нашёл бы тег
        refs/tags/refs/remotes/origin/main на непросмотренный коммит X."""
        reviewed = self._reviewed(repo)
        repo.git("checkout", "-q", "-b", "side", repo.main)
        repo.commit("unreviewed\n", name="x")
        side = repo.head
        repo.git("checkout", "-q", "feat")
        repo.git("merge", "-q", "--no-edit", "side")
        repo.git("update-ref", "-d", "refs/remotes/origin/main")
        repo.git("tag", "refs/remotes/origin/main", side)
        assert hw_merge._main_sha(repo.path) is None
        assert not hw_merge._mechanical_main_merges(repo.path, reviewed, repo.head)
        d = repo.decide()
        assert not d.allowed and not d.review.ok and d.review.basis is None

    def test_chain_of_exactly_the_limit_carries_and_one_more_does_not(self, repo, monkeypatch):
        """Codex, круг 2 на #870: цепочка ровно из предела слияний отклонялась."""
        monkeypatch.setattr(hw_merge, "_CARRY_MAX_MERGES", 2)
        reviewed = self._reviewed(repo)
        for n in range(2):
            repo.main_change(f"main {n}\n")
            repo.git("merge", "-q", "--no-edit", "origin/main")
        assert hw_merge._mechanical_main_merges(repo.path, reviewed, repo.head)
        repo.main_change("main 2\n")
        repo.git("merge", "-q", "--no-edit", "origin/main")
        assert not hw_merge._mechanical_main_merges(repo.path, reviewed, repo.head)

    def test_return_receipt_on_r_is_not_carried(self, repo):
        reviewed = self._reviewed(repo, verdict="return")
        repo.main_change()
        repo.git("merge", "-q", "--no-edit", "origin/main")
        d = repo.decide()
        assert not d.allowed and not d.review.ok and d.review.basis is None
        assert any("квитанци" in r for r in d.review.reasons)


class TestReceiptEvidence:
    """review712-r2: hw-merge re-verifies the durable evidence of every receipt that can affect
    the decision; missing or altered evidence is reported and counted nowhere."""

    def test_a_claude_receipt_without_its_stream_is_not_counted(self, repo):
        repo.commit("2\n")
        repo.claude_receipt(repo.head)
        hw_review.evidence_path(hw_review.receipt_path(repo.state, repo.path, repo.head)).unlink()
        d = repo.decide()
        assert not d.allowed and not d.review.ok
        assert len(d.notes) == 1 and "missing" in d.notes[0]

    def test_a_claude_receipt_with_altered_stream_bytes_is_not_counted(self, repo):
        repo.commit("2\n")
        repo.claude_receipt(repo.head)
        stream = hw_review.evidence_path(hw_review.receipt_path(repo.state, repo.path, repo.head))
        stream.write_bytes(stream.read_bytes() + b"\n")
        d = repo.decide()
        assert not d.allowed and not d.review.ok
        assert len(d.notes) == 1 and "stream_sha256" in d.notes[0]

    def test_a_forged_accept_does_not_match_the_stream_answer(self, repo):
        repo.commit("2\n")
        repo.claude_receipt(repo.head, verdict="return")
        path = hw_review.receipt_path(repo.state, repo.path, repo.head)
        receipt = json.loads(path.read_text(encoding="utf-8"))
        accept = f"ВЕРДИКТ: ПРИНЯТО\nSHA: {repo.head}\n"
        receipt.update({"verdict": "accept", "verdict_text": "ПРИНЯТО", "answer": accept})
        receipt["reviewer"]["answer"] = accept
        hw_review.write_receipt(path, receipt)
        assert hw_review.receipt_problem(receipt) is None  # the file is internally consistent
        d = repo.decide()
        assert not d.allowed and not d.review.ok
        assert len(d.notes) == 1 and "answer" in d.notes[0] and "stream" in d.notes[0]

    def test_evidence_of_a_receipt_outside_the_branch_is_not_traversed(self, repo):
        repo.commit("2\n")
        repo.claude_receipt(repo.head)
        tree = repo.git("rev-parse", "HEAD^{tree}")
        other = repo.git("commit-tree", tree, "-m", "dangling")
        repo.claude_receipt(other)
        hw_review.evidence_path(hw_review.receipt_path(repo.state, repo.path, other)).unlink()
        d = repo.decide()
        assert d.allowed and d.notes == []

    def test_the_decision_reads_evidence_from_any_cwd(self, repo, monkeypatch, tmp_path):
        repo.commit("2\n")
        repo.claude_receipt(repo.head)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        d = repo.decide()
        assert d.allowed and d.notes == []

    def test_a_codex_receipt_with_a_journal_on_disk_that_is_not_this_review_is_not_counted(self, repo):
        repo.commit("2\n")
        journal = repo.path.parent / "journal.jsonl"
        journal.write_text("not a journal\n", encoding="utf-8")
        answer = f"ВЕРДИКТ: ПРИНЯТО\nSHA: {repo.head}\n"
        data = {"schema": hw_review.SCHEMA, "verdict": "accept", "verdict_text": "ПРИНЯТО", "sha": repo.head,
                "answer": answer, "thread_id": "t", "journal": str(journal),
                "journal_sha256": hashlib.sha256(journal.read_bytes()).hexdigest(),
                "brief_sha256": "y", "reviewed_at": "2026-11-27T10:00:00+00:00"}
        hw_review.write_receipt(hw_review.receipt_path(repo.state, repo.path, repo.head), data)
        d = repo.decide()
        assert not d.allowed and not d.review.ok
        assert len(d.notes) == 1 and "journal" in d.notes[0]

    def test_a_codex_receipt_whose_journal_was_cleaned_up_keeps_its_validity(self, repo):
        repo.commit("2\n")
        answer = f"ВЕРДИКТ: ПРИНЯТО\nSHA: {repo.head}\n"
        data = {"schema": hw_review.SCHEMA, "verdict": "accept", "verdict_text": "ПРИНЯТО", "sha": repo.head,
                "answer": answer, "thread_id": "t", "journal": str(repo.path.parent / "gone.jsonl"),
                "journal_sha256": "x", "brief_sha256": "y", "reviewed_at": "2026-11-27T10:00:00+00:00"}
        hw_review.write_receipt(hw_review.receipt_path(repo.state, repo.path, repo.head), data)
        d = repo.decide()
        assert d.allowed and d.notes == []

    def test_a_codex_receipt_whose_journal_was_cleaned_up_without_answer_cannot_open_gate(self, repo):
        """R2 detail: an accepting receipt without live journal or recorded answer fails evidence check."""
        repo.commit("2\n")
        data = {"schema": hw_review.SCHEMA, "verdict": "accept", "verdict_text": "ПРИНЯТО", "sha": repo.head,
                "thread_id": "t", "journal": str(repo.path.parent / "gone.jsonl"),
                "journal_sha256": "x", "brief_sha256": "y", "reviewed_at": "2026-11-27T10:00:00+00:00"}
        hw_review.write_receipt(hw_review.receipt_path(repo.state, repo.path, repo.head), data)
        d = repo.decide()
        assert not d.allowed and not d.review.ok
        assert len(d.notes) == 1 and "missing source journal and no embedded answer" in d.notes[0]

    def test_a_codex_return_receipt_whose_journal_was_cleaned_up_preserves_refusal(self, repo):
        """R2 detail: genuine refusal is preserved and holds the gate even without journal or answer."""
        repo.commit("2\n")
        data = {"schema": hw_review.SCHEMA, "verdict": "return", "verdict_text": "ВОЗВРАТ", "sha": repo.head,
                "thread_id": "t", "journal": str(repo.path.parent / "gone.jsonl"),
                "journal_sha256": "x", "brief_sha256": "y", "reviewed_at": "2026-11-27T10:00:00+00:00"}
        hw_review.write_receipt(hw_review.receipt_path(repo.state, repo.path, repo.head), data)
        d = repo.decide()
        assert not d.allowed and any("ВОЗВРАТ" in r for r in d.review.reasons) and d.notes == []

    def test_a_modern_codex_accept_with_missing_journal_blocks_merge(self, repo):
        """review712-r6: a modern Codex acceptance cannot open the gate on embedded answer alone
        when the source journal is missing."""
        repo.commit("2\n")
        common = hw_review.git_common_dir(repo.path)
        data = {"schema": hw_review.SCHEMA, "verdict": "accept", "verdict_text": "ПРИНЯТО", "sha": repo.head,
                "answer": f"ВЕРДИКТ: ПРИНЯТО\nSHA: {repo.head}\n",
                "thread_id": "t", "journal": str(repo.path.parent / "gone.jsonl"),
                "journal_sha256": "x", "journal_bytes": 123,
                "reviewed_cwd": str(repo.path.parent / "removed-wt"),
                "repo_common_dir": common,
                "reviewer_family": "gpt", "reviewer_model": ["gpt-6.2-sol"],
                "reviewer_provider": ["openai"],
                "brief_sha256": "y", "reviewed_at": "2026-12-01T07:00:00+00:00"}
        hw_review.write_receipt(hw_review.receipt_path(repo.state, repo.path, repo.head), data)
        d = repo.decide()
        assert not d.allowed and not d.review.ok
        assert len(d.notes) == 1 and "missing source journal" in d.notes[0]

    def test_a_modern_codex_return_with_missing_journal_still_blocks_and_counts_for_override(self, repo):
        """review712-r6: conservative blocking return stays valid even when its journal is gone."""
        common = hw_review.git_common_dir(repo.path)
        for text in ("2\n", "3\n"):
            repo.commit(text)
            data = {"schema": hw_review.SCHEMA, "verdict": "return", "verdict_text": "ВОЗВРАТ", "sha": repo.head,
                    "answer": f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {repo.head}\n1. `f:1` · **блокирующая** · issue\n",
                    "thread_id": "t", "journal": str(repo.path.parent / "gone.jsonl"),
                    "journal_sha256": "x", "journal_bytes": 123,
                    "reviewed_cwd": str(repo.path.parent / "removed-wt"),
                    "repo_common_dir": common,
                    "reviewer_family": "gpt", "reviewer_model": ["gpt-6.2-sol"],
                    "reviewer_provider": ["openai"],
                    "brief_sha256": "y", "reviewed_at": "2026-12-01T07:00:00+00:00"}
            hw_review.write_receipt(hw_review.receipt_path(repo.state, repo.path, repo.head), data)
        d = repo.decide()
        assert not d.allowed and any("ВОЗВРАТ" in r for r in d.review.reasons) and d.notes == []
        assert repo.decide(override="второй ВОЗВРАТ, блокеров нет").allowed


class TestExternalHelpers:
    """review712-r2: checking receipt equivalence never runs a configured external merge driver,
    and an unreadable config is a refusal rather than an empty driver list."""

    def test_a_configured_merge_driver_does_not_run(self, repo):
        # A common base with a three-line file; reviewed changes line 1, main changes line 3.
        (repo.path / ".gitattributes").write_text("f merge=evil\n", encoding="utf-8")
        (repo.path / "f").write_text("1\n2\n3\n", encoding="utf-8")
        repo.git("add", ".")
        repo.git("commit", "-qm", "base for the driver")
        common = repo.head
        repo.git("branch", "-f", "main", common)
        repo.git("update-ref", "refs/remotes/origin/main", common)
        (repo.path / "f").write_text("feat\n2\n3\n", encoding="utf-8")
        repo.git("add", ".")
        repo.git("commit", "-qm", "feat")
        reviewed = repo.head
        repo.claude_receipt(reviewed)
        repo.git("checkout", "-q", "main")
        (repo.path / "f").write_text("1\n2\nmain\n", encoding="utf-8")
        repo.git("add", ".")
        repo.git("commit", "-qm", "main")
        base = repo.head
        repo.git("update-ref", "refs/remotes/origin/main", base)
        repo.git("checkout", "-q", "feat")
        repo.git("merge", "-q", "--no-edit", "main")  # no driver configured yet: a normal merge
        marker = repo.path.parent / "driver-ran"
        repo.git("config", "merge.evil.driver", f'sh -c "echo RAN > {marker}; exit 0"')
        d = repo.decide()
        assert not marker.exists() and not d.review.ok  # conflict instead of executing the command
        # negative control: the same driver does run when the guard is not applied
        repo.git("merge-tree", "--write-tree", reviewed, base)
        assert marker.exists()

    def test_an_unreadable_config_refuses_the_merge_check(self, repo, monkeypatch):
        real_run = subprocess.run

        def broken_config(argv, *args, **kwargs):
            if "config" in argv and "--get-regexp" in argv:
                return subprocess.CompletedProcess(argv, 128, stdout="", stderr="fatal: bad config")
            return real_run(argv, *args, **kwargs)

        monkeypatch.setattr(hw_merge.subprocess, "run", broken_config)
        assert hw_merge._merge_tree(repo.path, repo.head, repo.main) is None


class TestReceiptVerdict:
    """review712 (finding 2): `verdict` is what the gates read and `verdict_text` the reviewer's own
    word. A return whose verdict became accept over «ВОЗВРАТ», or a receipt that lost or corrupted
    one of the two, is reported and counts neither for nor against the merge — on a Codex receipt
    as on a Claude Opus one. The pairs the tool writes keep their rules, the legacy return over an
    accepting word included."""

    def write_codex(self, repo, sha, **top):
        data = {"schema": hw_review.SCHEMA, "verdict": "return", "verdict_text": "ВОЗВРАТ", "sha": sha,
                "thread_id": "t", "journal": "j", "journal_sha256": "x", "brief_sha256": "y",
                "reviewed_at": "2026-11-27T10:00:00+00:00", "approval_policy": "never"}
        for key, value in top.items():
            if value is None and key in data:
                data.pop(key)
            else:
                data[key] = value
        hw_review.write_receipt(hw_review.receipt_path(repo.state, repo.path, sha), data)

    @pytest.mark.parametrize("kind", ["codex", "claude"])
    def test_a_return_whose_verdict_became_accept_does_not_open_the_gate(self, repo, capsys, kind):
        repo.commit("2\n")
        if kind == "codex":
            self.write_codex(repo, repo.head, verdict="accept")
        else:
            repo.claude_receipt(repo.head, verdict="accept", verdict_text="ВОЗВРАТ")
        d = repo.decide()
        assert not d.allowed and not d.review.ok
        assert len(d.notes) == 1 and "verdict_text" in d.notes[0] and "ВОЗВРАТ" in d.notes[0]
        assert any("квитанци" in r for r in d.review.reasons)  # no accept is left
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625"]) == 1
        out = capsys.readouterr().out
        assert "не засчитано" in out and "verdict_text" in out and "можно слить" not in out

    @pytest.mark.parametrize("kind", ["codex", "claude"])
    def test_single_field_verdict_flip_of_return_with_blocking_body_is_rejected(self, repo, capsys, kind):
        """review712-r2: an accepting title with a blocking body is a return; flipping only verdict
        to accept without changing the answer evidence fails recomputation."""
        repo.commit("2\n")
        answer = f"ВЕРДИКТ: ПРИНЯТО с заметками\nSHA: {repo.head}\n1. `tools/hw_review.py:726` · **блокирующая** · issue\n"
        if kind == "codex":
            self.write_codex(repo, repo.head, verdict="accept", verdict_text="ПРИНЯТО с заметками", answer=answer)
        else:
            repo.claude_receipt(repo.head, verdict="accept", verdict_text="ПРИНЯТО с заметками", answer=answer)
        d = repo.decide()
        assert not d.allowed and not d.review.ok
        assert len(d.notes) == 1 and "does not match answer evidence" in d.notes[0]
        assert any("квитанци" in r for r in d.review.reasons)
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625"]) == 1
        assert "не засчитано" in capsys.readouterr().out

    @pytest.mark.parametrize("top, field", [
        ({"verdict": None}, "verdict"),
        ({"verdict": "ACCEPT"}, "verdict"),
        ({"verdict": "banana"}, "verdict"),
        ({"verdict_text": None}, "verdict_text"),
        ({"verdict_text": ""}, "verdict_text"),
        ({"verdict_text": "ПРИНЯТО с замечаниями"}, "verdict_text"),
        ({"verdict": "return", "verdict_text": ""}, "verdict_text"),
    ], ids=lambda v: v if isinstance(v, str) else ",".join(f"{k}={x}" for k, x in v.items()))
    def test_a_lost_or_corrupted_field_is_reported_and_counts_neither_way(self, repo, capsys, top, field):
        """A corrupted return blocks nothing and opens no override: the receipt is evidence of nothing."""
        repo.commit("2\n")
        self.write_codex(repo, repo.head, **top)
        d = repo.decide(override="x")
        assert not d.allowed and not d.overrides and d.review.reasons
        assert len(d.notes) == 1 and d.notes[0].startswith("квитанция " + repo.head) and field in d.notes[0]
        assert any("второго ВОЗВРАТ" in r for r in d.reasons)  # not counted as a return
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625"]) == 1
        assert "не засчитано" in capsys.readouterr().out

    def test_a_legacy_return_over_an_accepting_word_holds_the_gate_and_counts_for_override(self, repo):
        """Since #647 the word of the reviewer is kept verbatim when a blocking finding in the body
        overrules it: a real receipt of 28.11 is (`return`, «ПРИНЯТО с заметками»). It is a return."""
        repo.commit("2\n")
        self.write_codex(repo, repo.head, verdict_text="ПРИНЯТО с заметками")
        d = repo.decide()
        assert not d.allowed and d.notes == [] and any("ВОЗВРАТ" in r for r in d.review.reasons)
        repo.commit("3\n")
        self.write_codex(repo, repo.head, verdict_text="ПРИНЯТО с заметками")
        assert repo.decide(override="x").allowed

    @pytest.mark.parametrize("word", ["ПРИНЯТО", "ПРИНЯТО с заметками", "ACCEPT"])
    def test_legacy_accepting_pairs_still_merge(self, repo, word):
        repo.commit("2\n")
        answer = (f"Вердикт: {word} SHA={repo.head}" if word == "ACCEPT"
                  else f"ВЕРДИКТ: {word}\nSHA: {repo.head}\n")
        self.write_codex(repo, repo.head, verdict="accept", verdict_text=word, answer=answer)
        assert repo.decide().allowed

    @pytest.mark.parametrize("word", ["ПРИНЯТО", "ПРИНЯТО с заметками", "ACCEPT"])
    def test_legacy_accept_without_answer_or_live_journal_cannot_merge(self, repo, word):
        """Minimal old test dictionaries without an answer or live journal cannot prove acceptance."""
        repo.commit("2\n")
        self.write_codex(repo, repo.head, verdict="accept", verdict_text=word)
        d = repo.decide()
        assert not d.allowed and not d.review.ok
        assert len(d.notes) == 1 and "missing source journal and no embedded answer" in d.notes[0]
        assert any("нет квитанции ревью с ACCEPT/ПРИНЯТО" in r for r in d.review.reasons)


class TestPrivateManifest:
    def test_stale_origin_without_private_manifest_is_not_a_server_check(self, repo, monkeypatch):
        """Репо без закрытого манифеста на сервер не ходит (ревью круга 3 #902, п. 2):
        сверка с сервером нужна только на пути --apply с применимой доверенной проверкой."""
        repo.commit("feature\n")
        repo.receipt(repo.head)
        repo.git("update-ref", "refs/heads/main", repo.head)
        calls = []
        monkeypatch.setattr(hw_merge, "_remote_main_sha", lambda _: calls.append("ls-remote"))
        decision = repo.decide()
        assert calls == [], "решение без слияния сходило на сервер"
        assert decision.allowed and decision.manifest_base is None

    """Доверенная проверка закрытого манифеста в hw-merge (круг 2): граница доверия — хост,
    не CI; код проверки всегда из origin/main; применимость — по актуальному origin/main."""

    def test_foreign_public_manifest_without_private_does_not_block(self, repo):
        """Чужой репо с иной схемой manifest.yaml и без закрытого манифеста слияние
        не отказывает: разбор манифестов — только когда проверка применима (ревью круга 3, п. 6)."""
        (repo.path / "manifest.yaml").write_text("- name: x\n  path: a\n  path: b\n")
        repo.commit_all("foreign manifest schema")
        repo.receipt(repo.head)
        decision = repo.decide()
        assert decision.allowed, decision.reasons

    def test_bad_public_manifest_refused_with_private_manifest(self, repo):
        """Когда закрытый манифест применим, битый manifest.yaml по-прежнему отказ:
        единый разбор parse_manifest_pair (ревью круга 3, п. 6)."""
        repo.manifest_on_main()
        (repo.path / "manifest.yaml").write_text("- name: x\n  path: a\n  path: b\n")
        repo.commit_all("bad public manifest")
        decision = repo.decide()
        assert any("повторено поле path" in r for r in decision.reasons), decision.reasons

    def test_unreachable_server_refuses_apply_with_private_manifest(self, repo, monkeypatch):
        """--apply с применимым закрытым манифестом при недоступном сервере — отказ:
        защита ls-remote из prev-rev сохранена на пути слияния (ревью круга 3, п. 2)."""
        repo.manifest_on_main()
        repo.commit("2\n")
        repo.receipt(repo.head)
        monkeypatch.setattr(hw_merge, "_remote_main_sha", lambda _: None)
        decision = repo.decide(apply=True)
        assert not decision.allowed
        assert any("локальный origin/main не совпадает с сервером: git fetch origin" in r
                   for r in decision.reasons)

    def test_observe_does_not_touch_server_with_private_manifest(self, repo, monkeypatch):
        """--observe в репо с закрытым манифестом на сервер не ходит (ревью круга 3, п. 2):
        ls-remote внесён в decide() коммитом prev-rev безусловно — только --apply его требует."""
        repo.manifest_on_main()
        repo.commit("2\n")
        repo.receipt(repo.head)
        calls = []
        monkeypatch.setattr(hw_merge, "_remote_main_sha", lambda _: calls.append("ls-remote"))
        decision = repo.decide()
        assert calls == [], "--observe сходил на сервер"
        assert decision.allowed and decision.manifest_base is not None

    @pytest.mark.parametrize("where", ["public", "private", "main"])
    def test_duplicate_path_is_refused(self, repo, where):
        repo.manifest_on_main()
        if where == "main":
            repo.git("checkout", "-q", "main")
        path = repo.path / ("manifest.yaml" if where == "public" else "manifest.private.yaml")
        text = path.read_text()
        path.write_text(text.replace("    path:", "    path: alternate\n    path:", 1))
        repo.commit_all("duplicate path")
        if where == "main":
            repo.git("update-ref", "refs/remotes/origin/main", repo.head)
            repo.git("checkout", "-q", "feat")
        decision = repo.decide()
        assert any("повторено поле path" in r for r in decision.reasons), decision.reasons

    def test_apply_without_private_manifest_merges_without_server_check(self, repo, capsys):
        """Репо без закрытого манифеста: --apply не сверяется с сервером и сливает
        (ревью круга 3, п. 2); остановка по серверу — только при применимой проверке."""
        repo.commit("feature\n")
        repo.receipt(repo.head)
        repo.bump_server = "HEAD"
        repo.sync()
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply"]) == 0
        calls = json.loads((repo.bindir / "gh_state.json").read_text())["calls"]
        assert [c[:2] for c in calls] == [["pr", "view"], ["pr", "view"], ["pr", "merge"]]

    def test_noncanonical_entry_path_is_refused(self, repo):
        """path записи вне канона (./, ../, абсолютный, обратные слэши) — отказ доверенной
        проверкой по общим правилам manifest_io (ревью круга 3, п. 3)."""
        repo.manifest_on_main()
        repo.commit("2\n")
        priv = (repo.path / "manifest.private.yaml").read_text(encoding="utf-8")
        (repo.path / "manifest.private.yaml").write_text(
            priv.replace("    path: models.yaml", "    path: ./models.yaml"), encoding="utf-8")
        repo.commit_all("dot path entry")
        d = repo.decide()
        assert not d.allowed
        assert any("неканоничный path" in r for r in d.reasons), d.reasons

    def test_manifest_io_entry_in_private_is_refused(self, repo):
        """Перенос записи manifest-io в закрытый манифест — отказ hw-merge, как у гейта и
        хука (ревью круга 3, п. 7: место записи manifest-io)."""
        repo.manifest_on_main()
        repo.commit("2\n")
        io_sha = hashlib.sha256((HW_ROOT / "install" / "manifest_io.py").read_bytes()).hexdigest()
        (repo.path / "manifest.private.yaml").write_text(
            "orchestration:\n"
            "  - name: manifest-io\n    path: install/manifest_io.py\n    kind: own\n"
            f'    sha256: "{io_sha}"\n'
            "  - name: model-registry-data\n    path: models.yaml\n    kind: own\n"
            f'    sha256: "{hashlib.sha256(b"registry\\n").hexdigest()}"\n', encoding="utf-8")
        repo.commit_all("manifest-io moved into the private manifest")
        d = repo.decide()
        assert not d.allowed
        assert any("manifest-io" in r and "manifest.yaml" in r for r in d.reasons), d.reasons

    def test_broken_private_entry_blocks(self, repo):
        repo.manifest_on_main()
        repo.commit("2\n")
        (repo.path / "models.yaml").write_text("tampered\n")
        repo.commit_all("tamper registry")
        d = repo.decide()
        assert not d.allowed and d.manifest_base is not None
        assert any("закрытый манифест не прошёл проверку доверенным кодом main" in r
                   for r in d.reasons)

    def test_stale_base_does_not_bypass(self, repo):
        """merge-base без закрытого файла, а в актуальном origin/main он есть, head сломан —
        отказ: применимость решается по текущему origin/main, не по merge-base."""
        repo.commit("2\n")  # ветка отросла ДО введения закрытого файла
        repo.manifest_on_main(update_branch=False)
        (repo.path / "hooks").mkdir(exist_ok=True)
        (repo.path / "hooks" / "rogue.py").write_text("# хук без записи в манифесте\n")
        repo.commit_all("head adds unmanifested hook")
        d = repo.decide()
        assert not d.allowed
        assert any("закрытый манифест не прошёл проверку доверенным кодом main" in r
                   for r in d.reasons)

    def test_marker_hidden_by_export_ignore_still_refused(self, repo):
        """Маркер, спрятанный export-ignore в head, всё равно отказ: сборка по точным blob
        (не git archive), а доверенная проверка всегда private."""
        repo.manifest_on_main()
        repo.commit("2\n")
        (repo.path / "PUBLIC_SNAPSHOT").write_text("выгрузка\n")
        (repo.path / ".gitattributes").write_text("PUBLIC_SNAPSHOT export-ignore\n")
        repo.commit_all("hide the marker from archives")
        d = repo.decide()
        assert not d.allowed
        assert any("маркер открытой копии в закрытом дереве" in r for r in d.reasons)

    def test_symlink_entry_refused_before_running_any_head_code(self, repo):
        """path-запись — симлинк в дереве слияния: отказ сборки hw-merge, гейт не запускается."""
        repo.manifest_on_main()
        repo.commit("2\n")
        (repo.path / "models.yaml").unlink()
        (repo.path / "models.yaml").symlink_to("data/thing.txt")
        repo.commit_all("models.yaml is now a symlink")
        d = repo.decide()
        assert not d.allowed
        assert any("симлинк в дереве слияния" in r for r in d.reasons)

    def test_fake_marker_and_deleted_private_refused(self, repo):
        """head прячет закрытый файл и кладёт подложный PUBLIC_SNAPSHOT; в main он есть —
        отказ доверенной проверкой (private без маркера не собирается)."""
        repo.manifest_on_main()
        repo.commit("2\n")
        (repo.path / "manifest.private.yaml").unlink()
        (repo.path / "PUBLIC_SNAPSHOT").write_text("подделка\n")
        repo.commit_all("fake public copy")
        d = repo.decide()
        assert not d.allowed
        assert any("маркер открытой копии в закрытом дереве" in r for r in d.reasons)

    def test_substituted_gate_code_still_refused(self, repo):
        """manifest_sha.py и manifest_io из head подменены на exit 0, записи сломаны — всё
        равно отказ: в собранном дереве исполняется код main."""
        repo.manifest_on_main()
        repo.commit("2\n")
        (repo.path / ".github" / "checks" / "manifest_sha.py").write_text("import sys\nsys.exit(0)\n")
        (repo.path / "install" / "manifest_io.py").write_text("raise SystemExit(0)\n")
        (repo.path / "models.yaml").write_text("tampered\n")
        repo.commit_all("substitute the gate, break entries")
        d = repo.decide()
        assert not d.allowed
        assert any("закрытый манифест не прошёл проверку доверенным кодом main" in r
                   for r in d.reasons)

    def test_no_manifest_anywhere_is_silent(self, repo):
        """Ни в main, ни в head закрытого файла нет — без отказа, без заметок и без
        доверенной проверки, поэтому manifest_base пуст (ревью круга 3, п. 2 и 6)."""
        repo.commit("2\n")
        repo.receipt(repo.head)
        d = repo.decide()
        assert d.allowed and d.manifest_notes == [] and d.manifest_base is None

    def test_first_introduction_notes_and_does_not_block(self, repo):
        """Первое введение: в main закрытого файла ещё нет (код main его не знает), в дереве
        слияния он есть — проверка идёт кодом main, отказа нет, есть заметка."""
        repo.manifest_on_main(gate="old", private_file=False)
        repo.commit("2\n")
        (repo.path / "models.yaml").write_text("registry\n")
        models = hashlib.sha256(b"registry\n").hexdigest()
        (repo.path / "manifest.private.yaml").write_text(
            "orchestration:\n"
            "  - name: model-registry-data\n    path: models.yaml\n    kind: own\n"
            f'    sha256: "{models}"\n', encoding="utf-8")
        repo.commit_all("introduce the private manifest")
        repo.receipt(repo.head)
        d = repo.decide()
        assert d.allowed, d.reasons
        assert d.manifest_notes == [
            "первое введение manifest.private.yaml: доверенная проверка кодом main не знает закрытого файла"]

    def test_first_introduction_rejects_bad_private_sha_with_old_gate(self, repo):
        repo.manifest_on_main(gate="old", private_file=False)
        (repo.path / "manifest.private.yaml").write_text(
            "orchestration:\n  - name: model-registry-data\n    path: models.yaml\n"
            "    sha256: " + "0" * 64 + "\n")
        repo.commit_all("introduce private manifest with wrong SHA")
        repo.receipt(repo.head)
        decision = repo.decide()
        assert not decision.allowed
        assert any("SHA" in r for r in decision.reasons), decision.reasons

    def test_first_introduction_rejects_cross_file_duplicate_with_old_gate(self, repo):
        repo.manifest_on_main(gate="old", private_file=False)
        models = hashlib.sha256(b"registry\n").hexdigest()
        (repo.path / "manifest.private.yaml").write_text(
            f"- name: pub-thing\n  path: models.yaml\n  sha256: {models}\n")
        repo.commit_all("duplicate entry across manifests")
        repo.receipt(repo.head)
        decision = repo.decide()
        assert not decision.allowed
        assert any("повторено" in r for r in decision.reasons), decision.reasons

    def test_normal_head_passes_without_notes(self, repo):
        repo.manifest_on_main()
        repo.commit("2\n")
        repo.receipt(repo.head)
        d = repo.decide()
        assert d.allowed and d.manifest_notes == [] and d.manifest_base is not None

    def test_apply_merges_when_trusted_check_passes(self, repo, capsys, monkeypatch, tmp_path):
        repo.manifest_on_main()
        repo.commit("2\n")
        repo.receipt(repo.head)
        other = tmp_path / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=other, check=True)
        monkeypatch.chdir(other)
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply"]) == 0
        assert "можно слить" in capsys.readouterr().out
        calls = json.loads((repo.bindir / "gh_state.json").read_text())["calls"]
        assert calls[-1][:2] == ["pr", "merge"] and calls[-1][-2:] == ["--match-head-commit", repo.head]

    def test_head_changed_after_check_stops_apply(self, repo, capsys):
        """head сменился между доверенной проверкой и --apply — остановка без слияния."""
        repo.manifest_on_main()
        repo.commit("2\n")
        repo.receipt(repo.head)
        repo.head_later = "b" * 40
        repo.sync()
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply"]) == 1
        out = capsys.readouterr().out
        assert "base или head изменились после проверки" in out
        calls = json.loads((repo.bindir / "gh_state.json").read_text())["calls"]
        assert [c[:2] for c in calls] == [["pr", "view"], ["pr", "view"]]

    def test_base_changed_after_check_stops_apply(self, repo, capsys):
        """origin/main сменился между доверенной проверкой и --apply — остановка без слияния."""
        repo.manifest_on_main()
        repo.commit("2\n")
        repo.receipt(repo.head)
        repo.bump_server = "HEAD"  # фиксированный gh переуказывает main на «сервере» на втором pr view
        repo.sync()
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply"]) == 1
        out = capsys.readouterr().out
        assert "base или head изменились после проверки" in out
        calls = json.loads((repo.bindir / "gh_state.json").read_text())["calls"]
        assert [c[:2] for c in calls] == [["pr", "view"], ["pr", "view"]]

    def test_stale_local_origin_main_stops_apply(self, repo, capsys):
        """Локальный refs/remotes/origin/main устарел (на сервере main ушёл вперёд): проверка
        шла по старой базе — --apply останавливается по ls-remote (ревью Codex #902, п. 3)."""
        repo.manifest_on_main()
        repo.commit("2\n")
        repo.receipt(repo.head)
        repo.git("checkout", "-q", "main")
        (repo.path / "g").write_text("server moved\n")
        repo.git("add", "g")
        repo.git("commit", "-qm", "server moved")
        repo.git("checkout", "-q", "feat")  # origin/main локально не обновлён
        repo.sync()
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply"]) == 1
        assert "локальный origin/main не совпадает с сервером: git fetch origin" in capsys.readouterr().out
        calls = json.loads((repo.bindir / "gh_state.json").read_text())["calls"]
        assert not any(c[:2] == ["pr", "merge"] for c in calls)

    def test_private_manifest_emptied_is_refused(self, repo):
        """PR обнуляет manifest.private.yaml — отказ «без записей», одинаковый у всех трёх
        читателей (ревью Codex #902 п. 1; круг 3 п. 4)."""
        repo.manifest_on_main()
        repo.commit("2\n")
        (repo.path / "manifest.private.yaml").write_text("orchestration:\n", encoding="utf-8")
        (repo.path / "models.yaml").write_text("tampered\n")
        repo.commit_all("empty the private manifest")
        d = repo.decide()
        assert not d.allowed
        assert any("manifest.private.yaml без записей" in r for r in d.reasons), d.reasons

    def test_private_entry_moved_to_public_manifest_is_refused(self, repo):
        """Запись main ушла из закрытого манифеста (даже в открытый с верным SHA) — отказ."""
        repo.manifest_on_main()
        repo.commit("2\n")
        priv = (repo.path / "manifest.private.yaml").read_text(encoding="utf-8")
        entry = priv.split("orchestration:\n", 1)[1]
        (repo.path / "manifest.private.yaml").write_text(
            "orchestration:\n  - name: other\n    path: data/thing.txt\n    kind: own\n"
            f'    sha256: "{hashlib.sha256(b"payload\n").hexdigest()}"\n', encoding="utf-8")
        with (repo.path / "manifest.yaml").open("a", encoding="utf-8") as fh:
            fh.write(entry)
        repo.commit_all("move entry out of the private manifest")
        d = repo.decide()
        assert not d.allowed
        assert any("пропали записи main: model-registry-data (models.yaml)" in r for r in d.reasons), d.reasons

    def test_private_manifest_symlink_is_refused(self, repo):
        """manifest.private.yaml — симлинк на отсутствующий файл: отказ (ревью Codex #902, п. 2)."""
        repo.manifest_on_main()
        repo.commit("2\n")
        (repo.path / "manifest.private.yaml").unlink()
        (repo.path / "manifest.private.yaml").symlink_to("missing.yaml")
        repo.commit_all("private manifest is a dangling symlink")
        d = repo.decide()
        assert not d.allowed
        assert any("manifest.private.yaml в дереве слияния не обычный файл" in r for r in d.reasons), d.reasons

    def test_private_manifest_deleted_is_refused(self, repo):
        repo.manifest_on_main()
        repo.commit("2\n")
        (repo.path / "manifest.private.yaml").unlink()
        repo.commit_all("drop the private manifest")
        d = repo.decide()
        assert not d.allowed
        assert any("manifest.private.yaml удалён из дерева слияния" in r for r in d.reasons), d.reasons

    def test_empty_tree_marker_is_refused(self, repo):
        repo.manifest_on_main()
        empty = repo.git("mktree")
        listing = repo.git("ls-tree", "HEAD") + f"\n040000 tree {empty}\tPUBLIC_SNAPSHOT\n"
        tree = subprocess.run(["git", "mktree"], cwd=repo.path, input=listing, text=True,
                              capture_output=True, check=True).stdout.strip()
        commit = repo.git("commit-tree", tree, "-p", repo.head, "-m", "empty tree marker")
        repo.git("update-ref", "refs/heads/feat", commit)
        decision = repo.decide()
        assert any("маркер открытой копии в закрытом дереве" in r for r in decision.reasons), decision.reasons

    def test_public_snapshot_gitlink_is_refused(self, repo):
        """PUBLIC_SNAPSHOT как gitlink (mode 160000) — отказ (ревью Codex #902, п. 5)."""
        repo.manifest_on_main()
        repo.commit("2\n")
        repo.git("update-index", "--add", "--cacheinfo", f"160000,{repo.main},PUBLIC_SNAPSHOT")
        repo.git("commit", "-qm", "gitlink marker")
        d = repo.decide()
        assert not d.allowed
        assert any("маркер открытой копии в закрытом дереве" in r for r in d.reasons), d.reasons

    def test_head_module_is_never_imported_by_the_trusted_gate(self, repo, tmp_path):
        """PR кладёт install/zz_head_probe.py и записывает его в манифест (файл попадает в
        собранное дерево для сверки SHA). Гейт main импортирует модуль с таким именем: код из
        head исполниться не должен — путь импорта строится от файла гейта, не от дерева."""
        repo.manifest_on_main(gate="probe")
        marker = tmp_path / "head-code-ran"
        probe = f"open({str(marker)!r}, 'w').write('x')\n"
        (repo.path / "install" / "zz_head_probe.py").write_text(probe, encoding="utf-8")
        digest = hashlib.sha256(probe.encode("utf-8")).hexdigest()
        with (repo.path / "manifest.yaml").open("a", encoding="utf-8") as fh:
            fh.write(f"  - name: probe\n    path: install/zz_head_probe.py\n    kind: own\n"
                     f'    sha256: "{digest}"\n')
        repo.commit_all("head module")
        d = repo.decide()
        assert not marker.exists(), "код из head исполнился в доверенной проверке"
        assert d.manifest_base is not None

    def test_gate_importing_from_the_working_directory_is_not_run(self, repo, tmp_path):
        """Гейт main с путём импорта от рабочего каталога исполнил бы модуль из head: hw-merge
        отказывает и гейт не запускает (автоматическое ревью безопасности prev-rev)."""
        repo.manifest_on_main(gate="cwd")
        marker = tmp_path / "head-code-ran"
        probe = f"open({str(marker)!r}, 'w').write('x')\n"
        (repo.path / "install" / "zz_head_probe.py").write_text(probe, encoding="utf-8")
        digest = hashlib.sha256(probe.encode("utf-8")).hexdigest()
        with (repo.path / "manifest.yaml").open("a", encoding="utf-8") as fh:
            fh.write(f"  - name: probe\n    path: install/zz_head_probe.py\n    kind: own\n"
                     f'    sha256: "{digest}"\n')
        repo.commit_all("head module")
        d = repo.decide()
        assert not marker.exists(), "код из head исполнился"
        assert not d.allowed and any("импортирует из рабочего каталога" in r for r in d.reasons)


class TestMergeQueue:
    """Очередь на слияние: один замок flock на репозиторий GitHub в папке состояния
    hw-review; gh и hw-ci подменяются, замок настоящий."""

    def lock_path(self, repo):
        return hw_merge.queue_lock_path(repo.path)

    def holder(self, repo, tmp_path, content=None):
        """Отдельный процесс держит замок очереди, пока не появится файл release
        (но не дольше 120 секунд, чтобы не оставлять сирот при падении теста)."""
        path = self.lock_path(repo)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        release = tmp_path / "release"
        payload = json.dumps(content) if content is not None else ""
        script = (
            "import fcntl, os, time\n"
            f"fd = os.open({str(path)!r}, os.O_RDWR | os.O_CREAT, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "os.ftruncate(fd, 0)\n"
            f"os.write(fd, {payload!r}.encode())\n"
            f"open({str(tmp_path / 'held')!r}, 'w').close()\n"
            "deadline = time.time() + 120\n"
            f"while not os.path.exists({str(release)!r}) and time.time() < deadline:\n"
            "    time.sleep(0.05)\n"
        )
        return subprocess.Popen([sys.executable, "-c", script]), release

    def wait_marker(self, tmp_path):
        for _ in range(400):
            if (tmp_path / "held").exists():
                return
            time.sleep(0.05)
        assert (tmp_path / "held").exists(), "держатель не взял замок"

    def ci_env(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HW_GH_BUDGET_STATE", str(tmp_path / "budget.json"))
        monkeypatch.setenv("HW_CI_OUT", str(tmp_path / "ci-out"))

    def calls(self, repo):
        # sync() не пишет "calls": пусто, пока ни один gh-вызов не случился
        return json.loads((repo.bindir / "gh_state.json").read_text()).get("calls", [])

    def test_second_apply_refuses_while_the_lock_is_held(self, repo, tmp_path, capsys):
        holder, release = self.holder(repo, tmp_path, content={"pr": 777, "at": "2026-12-28T12:00:00"})
        try:
            self.wait_marker(tmp_path)
            rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply"])
            out = capsys.readouterr().out
            assert rc == 1 and "PR 777" in out and "12:00" in out and "--wait" in out
            assert self.calls(repo) == []  # ни одного вызова gh, слияния нет
        finally:
            release.write_text("")
            holder.wait(timeout=30)

    def test_busy_message_survives_broken_lock_content(self, repo, tmp_path, capsys):
        holder, release = self.holder(repo, tmp_path, content="не JSON {")
        try:
            self.wait_marker(tmp_path)
            rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply"])
            out = capsys.readouterr().out
            assert rc == 1 and "занята" in out and "--wait" in out and self.calls(repo) == []
        finally:
            release.write_text("")
            holder.wait(timeout=30)

    def test_wait_without_apply_is_a_usage_error(self, repo):
        with pytest.raises(SystemExit) as caught:
            hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--wait"])
        assert caught.value.code == 2

    def test_observe_never_takes_the_lock(self, repo, capsys):
        repo.commit("2\n")
        repo.receipt(repo.head)
        assert hw_merge.main(["--repo", str(repo.path), "--pr", "625"]) == 0
        assert not hw_merge.QUEUE_DIR.exists()

    def test_review_refusal_does_not_take_the_queue(self, repo, capsys):
        repo.commit("2\n")  # квитанции нет
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply", "--wait"])
        out = capsys.readouterr().out
        assert rc == 1 and any("квитанци" in x for x in out.splitlines())
        assert not hw_merge.QUEUE_DIR.exists()  # очередь не занималась
        assert [c[:2] for c in self.calls(repo)] == [["pr", "view"]]

    @pytest.mark.parametrize("conclusion", ["FAILURE", "SKIPPED"])
    def test_red_ci_refused_before_the_queue(self, repo, capsys, conclusion):
        repo.commit("2\n")
        repo.receipt(repo.head)
        repo.rollup = [check("tests", conclusion=conclusion), check("guards")]
        repo.sync()
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply", "--wait"])
        out = capsys.readouterr().out
        assert rc == 1 and f"tests={conclusion.lower()}" in out
        assert not hw_merge.QUEUE_DIR.exists()
        assert [c[:2] for c in self.calls(repo)] == [["pr", "view"]]

    @pytest.mark.parametrize("merge_state,pr_state,word", [
        ("DIRTY", "OPEN", "конфликт"),
        ("CLEAN", "CLOSED", "не открыт"),
        ("DRAFT", "DRAFT", "не открыт"),
    ])
    def test_dirty_or_closed_pr_refused_before_the_queue(self, repo, capsys, merge_state, pr_state, word):
        repo.commit("2\n")
        repo.receipt(repo.head)
        repo.merge_state, repo.pr_state = merge_state, pr_state
        repo.sync()
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply", "--wait"])
        out = capsys.readouterr().out
        assert rc == 1 and word in out
        assert not hw_merge.QUEUE_DIR.exists()

    def test_wait_waits_for_the_holder_and_merges(self, repo, tmp_path, monkeypatch):
        self.ci_env(monkeypatch, tmp_path)
        repo.commit("2\n")
        repo.receipt(repo.head)
        holder, release = self.holder(repo, tmp_path, content={"pr": 777, "at": "2026-12-28T12:00:00"})
        self.wait_marker(tmp_path)
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c",
             "import sys; from pathlib import Path; sys.path.insert(0, sys.argv.pop(1)); import hw_merge; "
             "hw_merge.QUEUE_DIR = Path(sys.argv.pop(1)); sys.exit(hw_merge.main())",
             str(TOOLS), str(hw_merge.QUEUE_DIR), "--repo", str(repo.path), "--pr", "625", "--apply", "--wait"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            import select
            readable, _, _ = select.select([proc.stdout], [], [], 60)
            assert readable, "ожидающий hw-merge не напечатал, кого ждёт"
            line = proc.stdout.readline()
            assert line.startswith("ждёт очередь на слияние") and "PR 777" in line
            release.write_text("")
            assert holder.wait(timeout=60) == 0
            rest = proc.communicate(timeout=120)[0]
            assert proc.returncode == 0 and "можно слить" in rest
            assert ["pr", "merge"] in [c[:2] for c in self.calls(repo)]
        finally:
            release.write_text("")
            holder.wait(timeout=60)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=30)

    def test_killed_holder_frees_the_queue(self, repo, tmp_path, capsys):
        repo.commit("2\n")
        repo.receipt(repo.head)
        holder, release = self.holder(repo, tmp_path)
        try:
            self.wait_marker(tmp_path)
            holder.kill()  # SIGKILL: замок снимает ядро
            holder.wait(timeout=30)
            rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply"])
            out = capsys.readouterr().out
            assert rc == 0 and "можно слить" in out
            assert self.calls(repo)[-1][:2] == ["pr", "merge"]
        finally:
            release.write_text("")
            holder.wait(timeout=30)

    def server_main_moves(self, repo):
        tree = repo.git("rev-parse", "main^{tree}")
        repo.git("update-ref", "refs/heads/main", repo.git("commit-tree", tree, "-p", "main", "-m", "moved"))

    @pytest.mark.parametrize("moments,rounds", [
        (["before"], 1), (["ci"], 2), (["decide"], 2), (["merge"], 2),
        (["before", "ci", "decide", "merge"], 3)])  # уход на decide и сразу на merge — одна попытка
    @pytest.mark.parametrize("merge_state", ["UNKNOWN", "BEHIND", "BLOCKED"])
    def test_main_moving_at_any_moment_is_retried(self, repo, capsys, monkeypatch, moments, rounds, merge_state):
        """Когда бы main ни ушла и что бы ни отвечал GitHub, ветка обновляется, ждёт CI своей
        новой головы и сливается один раз; сервер отставшую голову не принимает."""
        repo.commit("2\n")
        repo.receipt(repo.head)
        repo.merge_state = merge_state
        repo.sync()
        left, waits = list(moments), []

        def moving(moment, call):
            def wrapped(*args, **kwargs):
                if moment in left:
                    left.remove(moment)
                    self.server_main_moves(repo)
                return call(*args, **kwargs)
            return wrapped

        monkeypatch.setattr(hw_merge, "merge_in_queue", moving("before", hw_merge.merge_in_queue))
        monkeypatch.setattr(hw_merge, "wait_for_ci", moving("ci", lambda path, head: waits.append(head)))
        monkeypatch.setattr(hw_merge, "decide", moving("decide", hw_merge.decide))
        monkeypatch.setattr(hw_merge, "recheck_and_merge", moving("merge", hw_merge.recheck_and_merge))
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply", "--wait"])
        assert rc == 0, capsys.readouterr().out
        assert left == [] and len(waits) == rounds
        last = self.calls(repo)[-1]
        assert last[:2] == ["pr", "merge"] and last[-1] == waits[-1] == repo.git("rev-parse", "HEAD")
        repo.git("merge-base", "--is-ancestor", "main", waits[-1])

    def test_merge_failure_when_main_moved_retries_once(self, repo, capsys, monkeypatch, tmp_path):
        self.ci_env(monkeypatch, tmp_path)
        repo.commit("2\n")
        repo.receipt(repo.head)
        repo.merge_moves = 1  # первое слияние проваливается, серверная main уходит вперёд
        repo.sync()
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply", "--wait"])
        out = capsys.readouterr().out
        assert rc == 0 and "можно слить" in out
        merges = [c for c in self.calls(repo) if c[:2] == ["pr", "merge"]]
        assert len(merges) == 2  # вторая попытка после ухода main

    @pytest.mark.parametrize("reviewed", [True, False])
    def test_head_pushed_during_ci_waits_for_its_own_ci(self, repo, capsys, monkeypatch, reviewed):
        repo.commit("2\n")
        old = repo.head
        repo.receipt(old)
        repo.commit("3\n")
        new = repo.head
        if reviewed:
            repo.receipt(new)
        repo.views_script = [{"head": old}, {"head": old}]  # допуск и начало попытки, дальше — новая голова
        repo.head_json = new
        repo.sync()
        waits = []
        monkeypatch.setattr(hw_merge, "wait_for_ci", lambda path, head: waits.append(head))
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply", "--wait"])
        assert (rc, waits) == ((0, [old, new]) if reviewed else (1, [old]))
        assert (["pr", "merge"] in [c[:2] for c in self.calls(repo)]) is reviewed

    def test_override_without_two_returns_does_not_take_the_queue(self, repo, capsys):
        repo.commit("2\n")
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply", "--wait", "--override", "ок"])
        assert rc == 1 and not hw_merge.QUEUE_DIR.exists()

    def test_ci_wait_ignores_foreign_gh_repo(self, repo, monkeypatch):
        monkeypatch.setenv("GH_REPO", "other/repo")
        seen = []
        monkeypatch.setattr(hw_merge.subprocess, "run",
                            lambda argv, **kw: seen.append(kw["env"]) or subprocess.CompletedProcess(argv, 0))
        hw_merge.wait_for_ci(repo.path, "a" * 40)
        assert len(seen) == 1 and "GH_REPO" not in seen[0]

    def test_queue_lock_does_not_depend_on_state_or_url_form(self, repo, monkeypatch):
        urls = ["git@github.com:Org/repo.git", "https://github.com/org/repo", "https://github.com/org/repo.git/",
                "https://user:x@github.com/org/repo.git", "ssh://git@github.com:22/org/repo.git"]
        paths = set()
        for n, url in enumerate(urls):
            monkeypatch.setenv("HW_REVIEW_STATE", f"/tmp/s{n}")
            monkeypatch.setattr(hw_merge, "_try_git", lambda *a, url=url: url)
            paths.add(hw_merge.queue_lock_path(repo.path))
        assert len(paths) == 1

    def test_new_head_without_ci_yet_is_not_ready(self, repo, monkeypatch):
        repo.commit("2\n")
        repo.views_script = [{"rollup": []}, {}]
        repo.sync()
        slept = []
        monkeypatch.setattr(hw_merge.time, "sleep", slept.append)
        assert hw_merge.update_branch_head(repo.path, 625, "0" * 40) == repo.head
        assert len(slept) == 1

    def test_attempts_exhausted_after_five_retries(self, repo, capsys, monkeypatch, tmp_path):
        self.ci_env(monkeypatch, tmp_path)
        repo.commit("2\n")
        repo.receipt(repo.head)
        repo.merge_moves = 9  # main уходит при каждом слиянии
        repo.sync()
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply", "--wait"])
        out = capsys.readouterr().out
        assert rc == 1 and "попыток" in out
        merges = [c for c in self.calls(repo) if c[:2] == ["pr", "merge"]]
        assert len(merges) == hw_merge.QUEUE_ATTEMPTS

    @pytest.mark.parametrize("verdict,allowed", [("FAILURE", False), ("SUCCESS", True)])
    def test_rollup_not_the_waiter_decides_on_ci(self, repo, capsys, monkeypatch, tmp_path, verdict, allowed):
        """Отменённый старый запуск видит только hw-ci: годный PR он не блокирует, красный rollup — да."""
        self.ci_env(monkeypatch, tmp_path)
        repo.commit("2\n")
        repo.receipt(repo.head)
        repo.runs = [run_row(2), run_row(1, conclusion="cancelled")]
        done = [check("tests", conclusion=verdict), check("guards")]
        repo.views_script = [{}, {}, {"rollup": done}, {"rollup": done}, {"rollup": done}]
        repo.sync()
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply", "--wait"])
        assert (rc == 0) is allowed, capsys.readouterr().out
        assert (["pr", "merge"] in [c[:2] for c in self.calls(repo)]) is allowed

    def test_red_ci_under_the_lock_refuses_and_frees_the_lock(self, repo, capsys, monkeypatch, tmp_path):
        self.ci_env(monkeypatch, tmp_path)
        repo.commit("2\n")
        repo.receipt(repo.head)
        repo.views_script = [{}, {}, {"rollup": [check("tests", conclusion="FAILURE"), check("guards")]}]
        repo.sync()
        rc = hw_merge.main(["--repo", str(repo.path), "--pr", "625", "--apply", "--wait"])
        out = capsys.readouterr().out
        assert rc == 1 and "CI tests: FAILURE" in out
        assert ["pr", "merge"] not in [c[:2] for c in self.calls(repo)]
        fd = os.open(self.lock_path(repo), os.O_RDWR)  # замок свободен
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def test_worktrees_of_one_repository_share_the_queue_lock(self, repo, tmp_path):
        wt = tmp_path / "wt"
        repo.git("worktree", "add", str(wt), "main")
        assert hw_merge.queue_lock_path(wt) == self.lock_path(repo)
        other_root = tmp_path / "other"
        other_root.mkdir()
        other = Repo(other_root, None)  # другой репозиторий: замок свой
        assert hw_merge.queue_lock_path(other.path) != self.lock_path(repo)
