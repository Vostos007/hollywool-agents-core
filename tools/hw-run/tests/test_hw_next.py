"""Следующий шаг ветки по записям ревью (hw_next, задача #575, пп. 1 и 2).

Только внешнее поведение: временный git-репозиторий, квитанции и отметки возвратов
в песочнице (HW_REVIEW_STATE для квитанций, подменённый pwd для канонических
отметок), подставной gh — вызов `hw_run.main(["next", ...])` → код возврата,
шаг, причина и числа. Настоящих агентов, сети и GitHub нет; SHA и файлы —
песочница tmp_path, значения в примерах вымышленные. Правила строгого пути и
список обязательного CI берутся из песочницы (gate.toml) и config/ этого чекаута
(один источник — то, что и проверяем).
"""

import itertools
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # tools/hw-run: hw_run, hw_next
sys.path.insert(0, str(Path(__file__).resolve().parent))      # соседние тесты
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # tools/: hw_review
import hw_next  # noqa: E402
import hw_review  # noqa: E402  — тот же модуль, что у ревью: второго счёта нет
import hw_run  # noqa: E402

GIT_ID = ["-c", "user.name=Проверка", "-c", "user.email=proverka@example.invalid"]
OTHER_SHA = "e" * 40  # голова PR не этой ветки: синтаксис полный, объект не нужен


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *GIT_ID, *args],
                          check=True, capture_output=True, text=True, timeout=60)
    return proc.stdout.strip()


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Чистая ветка: база в origin/main, поверх — коммит с merge-gate.toml кандидата;
    квитанции в HW_REVIEW_STATE, канонические отметки — в подменённом доме (tmp_path)."""
    monkeypatch.setenv("HW_REVIEW_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(hw_review, "pwd",
                        SimpleNamespace(getpwuid=lambda uid: SimpleNamespace(pw_dir=str(tmp_path))))
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "f").write_text("base\n")
    git(repo, "add", "f")
    git(repo, "commit", "-qm", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")  # база есть с самого начала
    (repo / ".github").mkdir()
    (repo / ".github" / "merge-gate.toml").write_text('required = ["tests", "guards"]\n')
    git(repo, "add", ".github")
    git(repo, "commit", "-qm", "gate")
    return repo


ROUND_N = itertools.count()  # каждый круг — своё содержимое: пустой коммит не круг


def round(repo: Path, name: str = "f") -> str:
    """Коммит, получивший ВОЗВРАТ: правка, коммит и отметка возврата этого SHA."""
    (repo / name).write_text(f"round {next(ROUND_N)}\n")
    git(repo, "add", name)
    git(repo, "commit", "-qm", f"round {name}")
    sha = git(repo, "rev-parse", "HEAD")
    hw_review.write_return_mark(repo, sha)
    return sha


def write_receipt(repo: Path, sha: str, verdict: str, *, verdict_text: str | None = None,
                  repo_common_dir: str | None = None) -> Path:
    """Квитанция hw-review в песочной папке состояния: ровно поля, которые читает hw-next."""
    data = {"schema": hw_review.SCHEMA, "sha": sha, "verdict": verdict,
            "verdict_text": verdict_text or ("ПРИНЯТО" if verdict == "accept" else "ВОЗВРАТ"),
            "reviewed_at": "2026-12-28T12:00:00+00:00"}
    if repo_common_dir is not None:
        data["repo_common_dir"] = repo_common_dir
    path = hw_review.receipt_path(hw_review.default_state_dir(), repo, sha)
    return hw_review.write_receipt(path, data)


def run_next(repo: Path, capsys, *extra: str) -> tuple[int, list[str]]:
    """Вызов hw-run next в этом процессе: (код, строки stdout)."""
    code = hw_run.main(["next", "--workdir", str(repo), *extra])
    return code, capsys.readouterr().out.rstrip("\n").splitlines()


def gh_json(head: str, rollup: list) -> str:
    """stdout подставного gh pr view --json."""
    return json.dumps({"headRefOid": head, "statusCheckRollup": rollup})


def check(name: str, state: str, conclusion: str = "SUCCESS") -> dict:
    """Строка statusCheckRollup в форме CheckRun."""
    return {"__typename": "CheckRun", "name": name, "status": state, "conclusion": conclusion}


# --- unknown: папка грязная, база не найдена, запись повреждена, gh не ответил ---------------


def test_dirty_tree_is_unknown_never_merge(sandbox, capsys):
    (sandbox / "f").write_text("незакоммичено\n")
    code, out = run_next(sandbox, capsys)
    assert code == 2 and out[0] == "unknown"
    assert "не чиста" in out[1]


def test_missing_base_is_unknown(sandbox, capsys):
    git(sandbox, "update-ref", "-d", "refs/remotes/origin/main")
    code, out = run_next(sandbox, capsys)
    assert code == 2 and out[0] == "unknown"
    assert "origin/main" in out[1]


def test_corrupted_receipt_is_unknown(sandbox, capsys):
    sha = round(sandbox)
    write_receipt(sandbox, sha, "return")
    hw_review.receipt_path(hw_review.default_state_dir(), sandbox, sha).write_text("{битый json", encoding="utf-8")
    code, out = run_next(sandbox, capsys)
    assert code == 2 and out[0] == "unknown"
    assert "повреждена" in out[1]


def test_receipt_with_mismatched_sha_is_unknown(sandbox, capsys):
    sha = round(sandbox)
    path = hw_review.receipt_path(hw_review.default_state_dir(), sandbox, sha)
    hw_review.write_receipt(path, {"schema": hw_review.SCHEMA, "sha": "0" * 40,
                                   "verdict": "accept", "verdict_text": "ПРИНЯТО"})
    code, out = run_next(sandbox, capsys)
    assert code == 2 and out[0] == "unknown" and "повреждена" in out[1]


def test_receipt_with_wrong_verdict_pair_is_unknown(sandbox, capsys):
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept", verdict_text="ВОЗВРАТ")
    code, out = run_next(sandbox, capsys)
    assert code == 2 and out[0] == "unknown" and "повреждена" in out[1]


def blocking_answer(sha: str) -> str:
    """Принимающий заголовок с блокирующей находкой: hw-review считает это ВОЗВРАТОМ."""
    return f"ВЕРДИКТ: ПРИНЯТО\nSHA: {sha}\n1. `x.py:3` · **блокирующая** · падение"


def write_answer_receipt(repo: Path, sha: str, verdict: str) -> None:
    path = hw_review.receipt_path(hw_review.default_state_dir(), repo, sha)
    hw_review.write_receipt(path, {"schema": hw_review.SCHEMA, "sha": sha, "verdict": verdict,
                                   "verdict_text": "ПРИНЯТО", "answer": blocking_answer(sha)})


def test_return_under_accepting_title_is_a_return(sandbox, capsys):
    sha = round(sandbox)
    assert hw_review.parse_answer(blocking_answer(sha))[0] == "return"
    write_answer_receipt(sandbox, sha, "return")
    code, out = run_next(sandbox, capsys)
    assert code == 0 and out[0] == "fix"


def test_accept_against_the_recorded_answer_is_unknown(sandbox, capsys):
    sha = round(sandbox)
    write_answer_receipt(sandbox, sha, "accept")
    code, out = run_next(sandbox, capsys)
    assert code == 2 and out[0] == "unknown" and "повреждена" in out[1]


def test_gh_refusal_is_unknown(monkeypatch, sandbox, capsys):
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")

    def refuse(workdir, *args):
        raise hw_next.NextUnknown("gh не ответил: Not Found")
    monkeypatch.setattr(hw_next, "_gh", refuse)
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 2 and out[0] == "unknown" and "gh не ответил" in out[1]


def test_gh_timeout_is_converted_to_unknown(monkeypatch, sandbox, capsys):
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    real_run = subprocess.run

    def only_gh(argv, *args, **kwargs):
        """Git-чтения (rev-parse, diff) идут дальше, зависает только gh."""
        if argv[:1] == ["gh"]:
            raise subprocess.TimeoutExpired(cmd="gh", timeout=hw_next.GH_TIMEOUT_S)
        return real_run(argv, *args, **kwargs)
    monkeypatch.setattr(hw_next.subprocess, "run", only_gh)
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 2 and out[0] == "unknown" and "таймаут" in out[1]

    refused = SimpleNamespace(returncode=1, stderr="gh: Not Found (HTTP 404)", stdout="")
    monkeypatch.setattr(hw_next.subprocess, "run",
                        lambda argv, *a, **k: refused if argv[:1] == ["gh"] else real_run(argv, *a, **k))
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 2 and out[0] == "unknown" and "Not Found" in out[1]


def test_repo_without_pr_is_unknown(sandbox, capsys):
    code, out = run_next(sandbox, capsys, "--repo", "owner/name")
    assert code == 2 and out[0] == "unknown" and "--pr" in out[1]


# --- review / fix / decide / park -----------------------------------------------------------------


def test_no_verdict_below_limit_is_review(sandbox, capsys):
    round(sandbox)
    code, out = run_next(sandbox, capsys)
    assert code == 0 and out[0] == "review"
    assert "нет вердикта" in out[1] and "возвратов: 1" in out[2]


def test_return_normal_first_round_is_fix(sandbox, capsys):
    sha = round(sandbox)
    write_receipt(sandbox, sha, "return")
    code, out = run_next(sandbox, capsys)
    assert code == 0 and out[0] == "fix"
    assert "ВОЗВРАТ" in out[1] and "возвратов: 1" in out[2]


def test_return_normal_second_round_is_decide(sandbox, capsys):
    round(sandbox)
    sha = round(sandbox)
    write_receipt(sandbox, sha, "return")
    code, out = run_next(sandbox, capsys)
    assert code == 0 and out[0] == "decide"
    assert "упростить или разделить" in out[1] and "возвратов: 2" in out[2]
    assert "HEAD: " + sha[:12] in out[2]


@pytest.mark.parametrize("returns", [1, 2])
def test_return_strict_path_is_fix(sandbox, capsys, returns):
    """Строгий путь: 1–2 возврата — всё ещё fix, полный разбор (TruthSource #186)."""
    for _ in range(returns - 1):
        round(sandbox)
    (sandbox / "token.py").write_text("X = 1\n")  # слово правил: token
    git(sandbox, "add", "token.py")
    git(sandbox, "commit", "-qm", "strict path")
    sha = git(sandbox, "rev-parse", "HEAD")
    hw_review.write_return_mark(sandbox, sha)
    write_receipt(sandbox, sha, "return")
    code, out = run_next(sandbox, capsys)
    assert code == 0 and out[0] == "fix" and "строгий" in out[2]


def test_level_strict_only_raises_the_level(sandbox, capsys):
    """--level strict поднимает обычный путь: второй возврат остаётся fix, не decide."""
    round(sandbox)
    sha = round(sandbox)
    write_receipt(sandbox, sha, "return")
    code, out = run_next(sandbox, capsys, "--level", "strict")
    assert code == 0 and out[0] == "fix" and "строгий" in out[2]


@pytest.mark.parametrize("verdict", ["return", None])
def test_three_returns_without_accept_is_park(sandbox, capsys, verdict):
    """Всего 3 возврата и больше, на HEAD нет ПРИНЯТО — park при любом пути и вердикте."""
    round(sandbox)
    round(sandbox)
    sha = round(sandbox)
    if verdict:
        write_receipt(sandbox, sha, verdict)
    code, out = run_next(sandbox, capsys)
    assert code == 0 and out[0] == "park"
    assert "отложить" in out[1] and "PR остаётся открытым" in out[1]
    assert "возвратов: 3" in out[2]


def test_rereview_of_the_same_sha_keeps_the_return_counted(sandbox, capsys):
    """Повторное ревью того же SHA: квитанцию заменило ПРИНЯТО, возврат остаётся в счёте."""
    sha = round(sandbox)                    # первый круг — ВОЗВРАТ (отметка осталась)
    write_receipt(sandbox, sha, "accept")   # повторное ревью того же SHA — ПРИНЯТО
    code, out = run_next(sandbox, capsys, "--json")
    data = json.loads("\n".join(out))
    assert code == 0 and data["step"] == "wait"   # --pr не дан — CI не проверялся
    assert data["returns"] == 1 and data["verdict"] == "accept"


def test_receipt_of_other_repo_with_the_same_name_is_no_verdict(sandbox, capsys):
    """Папка состояния общая по имени репозитория: чужая квитанция — не вердикт этой ветки."""
    sha = round(sandbox)
    write_receipt(sandbox, sha, "return", repo_common_dir=str(sandbox.parent / "другой" / ".git"))
    code, out = run_next(sandbox, capsys)
    assert code == 0 and out[0] == "review"  # вердикта на HEAD нет; возврат 1 — ниже предела


# --- wait / fix / merge по CI ---------------------------------------------------------------------


def test_accept_without_pr_is_wait(sandbox, capsys):
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    code, out = run_next(sandbox, capsys)
    assert code == 0 and out[0] == "wait" and "--pr не дан" in out[1]


def test_accept_while_ci_runs_is_wait(monkeypatch, sandbox, capsys):
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a: gh_json(sha, [
        check("tests", "IN_PROGRESS"),
        check("guards", "COMPLETED", "SUCCESS")]))
    code, out = run_next(sandbox, capsys, "--pr", "7", "--repo", "owner/name")
    assert code == 0 and out[0] == "wait" and "CI идёт" in out[1] and "tests" in out[1]


def test_accept_with_failed_ci_is_fix(monkeypatch, sandbox, capsys):
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a: gh_json(sha, [
        check("tests", "COMPLETED", "FAILURE"),
        check("guards", "COMPLETED", "SUCCESS")]))
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 0 and out[0] == "fix" and "CI" in out[1]


def test_accept_right_after_push_is_wait_ci_not_started(monkeypatch, sandbox, capsys):
    """Сразу после push обязательной проверки ещё нет в rollup — CI не начался, не упал."""
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a: gh_json(sha, [
        check("guards", "COMPLETED", "SUCCESS")]))  # tests ещё нет в rollup
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 0 and out[0] == "wait"
    assert "не начался" in out[1] and "tests" in out[1]


def test_failed_required_beats_pending_is_fix(monkeypatch, sandbox, capsys):
    """Упавшая обязательная проверка — fix, даже пока другие проверки ещё идут."""
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a: gh_json(sha, [
        check("tests", "COMPLETED", "FAILURE"),
        check("guards", "IN_PROGRESS")]))
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 0 and out[0] == "fix" and "tests" in out[1] and "FAILURE" in out[1]


def test_failed_optional_check_is_fix_with_named_reason(monkeypatch, sandbox, capsys):
    """Упавшая необязательная проверка тоже не пускает hw-merge: fix, причина называет её."""
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a: gh_json(sha, [
        check("tests", "COMPLETED", "SUCCESS"),
        check("guards", "COMPLETED", "SUCCESS"),
        check("style", "COMPLETED", "FAILURE")]))
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 0 and out[0] == "fix" and "style" in out[1]


def test_pending_optional_check_is_wait_not_merge(monkeypatch, sandbox, capsys):
    """Неокончившаяся необязательная проверка: не merge (hw-merge её тоже не пропустит)."""
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a: gh_json(sha, [
        check("tests", "COMPLETED", "SUCCESS"),
        check("guards", "COMPLETED", "SUCCESS"),
        check("style", "IN_PROGRESS")]))
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 0 and out[0] == "wait" and "style" in out[1]


def test_skipped_required_is_fix_with_reason(monkeypatch, sandbox, capsys):
    """SKIPPED обязательная — fix с причиной: тестов не было, ожидание не поможет."""
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a: gh_json(sha, [
        check("tests", "COMPLETED", "SUCCESS"),
        check("guards", "COMPLETED", "SKIPPED")]))
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 0 and out[0] == "fix" and "guards" in out[1] and "SKIPPED" in out[1]


def test_gh_rollup_row_of_unexpected_shape_is_unknown(monkeypatch, sandbox, capsys):
    """Строка вместо объекта в statusCheckRollup — неожиданный JSON, а не трейсбек."""
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a:
                        json.dumps({"headRefOid": sha, "statusCheckRollup": ["tests"]}))
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 2 and out[0] == "unknown" and "JSON" in out[1]


def test_accept_with_green_ci_and_pr_head_is_merge(monkeypatch, sandbox, capsys):
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a: gh_json(sha, [
        check("tests", "COMPLETED", "SUCCESS"),
        {"__typename": "StatusContext", "context": "guards", "state": "SUCCESS"}]))
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 0 and out[0] == "merge"
    assert "hw-merge" in out[1] and f"голова PR: {sha[:12]}" in out[2]


def test_accept_when_pr_head_is_another_sha_is_review(monkeypatch, sandbox, capsys):
    """CI на другом SHA: зелёный rollup чужой головы не доказывает HEAD — не merge."""
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a: gh_json(OTHER_SHA, [
        check("tests", "COMPLETED", "SUCCESS"),
        check("guards", "COMPLETED", "SUCCESS")]))
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 0 and out[0] == "review" and "не равна HEAD" in out[1]


def test_gh_json_of_unexpected_shape_is_unknown(monkeypatch, sandbox, capsys):
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a: '{"headRefOid": "не-SHA"}')
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 2 and out[0] == "unknown" and "JSON" in out[1]


# --- вывод: слово шага, причина одной строкой, числа ------------------------------------------------


def test_plain_output_is_step_reason_numbers(sandbox, capsys):
    round(sandbox)
    sha = round(sandbox)
    write_receipt(sandbox, sha, "return")
    code, out = run_next(sandbox, capsys)
    assert code == 0 and len(out) == 3
    assert out[0] == "decide"
    assert out[1].count("\n") == 0  # причина — одна строка
    assert out[2] == f"возвратов: 2 · путь: обычный · HEAD: {sha[:12]}"


def test_json_output_carries_step_and_numbers(sandbox, capsys):
    sha = round(sandbox)
    write_receipt(sandbox, sha, "return")
    code, out = run_next(sandbox, capsys, "--json")
    data = json.loads("\n".join(out))
    assert code == 0
    assert data["step"] == "fix" and data["returns"] == 1
    assert data["level"] == "обычный" and data["head"] == sha
    assert data["verdict"] == "return" and data["pr"] is None


@pytest.mark.parametrize(("guard", "expected"), [("SUCCESS", "merge"), ("FAILURE", "fix")])
def test_reviewed_background_results_leave_guards_binding(monkeypatch, sandbox, capsys, guard, expected):
    (sandbox / ".github/merge-gate.toml").write_text('required = ["tests", "guards"]\nbackground_tests = true\n')
    git(sandbox, "commit", "-qam", "enable background tests")
    git(sandbox, "update-ref", "refs/remotes/origin/main", "HEAD")
    sha = round(sandbox)
    write_receipt(sandbox, sha, "accept")
    monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a: gh_json(sha, [
        check("tests", "COMPLETED", "FAILURE"), check("guards", "COMPLETED", guard)]))
    code, out = run_next(sandbox, capsys, "--pr", "7")
    assert code == 0 and out[0] == expected
    assert "зелёный на этом же SHA" not in out[1]


@pytest.mark.parametrize(("path", "expected"), [("tests/unit.py", "merge"), ("src/pay.py", "fix")])
def test_matrix_security_remains_required(monkeypatch, sandbox, capsys, path, expected):
    (sandbox / ".github/merge-gate.toml").write_text(
        'required = ["test (3.12)", "test (3.13)", "security"]\nbackground_tests = true\n')
    (sandbox / "ci_classes.txt").write_text("ordinary tests/\nrisky src/\n")
    git(sandbox, "add", ".")
    git(sandbox, "commit", "-qm", "enable matrix background tests")
    git(sandbox, "update-ref", "refs/remotes/origin/main", "HEAD")
    (sandbox / path).parent.mkdir()
    sha = round(sandbox, path)
    write_receipt(sandbox, sha, "accept")
    for guard in ("SUCCESS", "FAILURE"):
        monkeypatch.setattr(hw_next, "_gh", lambda workdir, *a: gh_json(sha, [
            check("test (3.12)", "COMPLETED", "FAILURE"), check("security", "COMPLETED", guard)]))
        code, out = run_next(sandbox, capsys, "--pr", "7")
        assert code == 0 and out[0] == (expected if guard == "SUCCESS" else "fix")
