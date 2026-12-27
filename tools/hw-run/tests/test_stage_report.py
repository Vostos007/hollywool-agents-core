"""Круги, возвраты и время слитых PR (stage_report.py): строки, сводка, отказы.

Только внешнее поведение: argv → код выхода, stdout/stderr и чтение состояния. Живая сеть
и домашняя папка не используются: gh подменён скриптом, протоколирующим вызовы и отвечающим
заготовленным JSON; состояние лежит в тестовом XDG_STATE_HOME (conftest._private_state).
Все квитанции и PR — вымышленные.
"""
import contextlib
import hashlib
import json
import os
import sys
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stage_report  # путь к tools/hw-run добавлен самим модулем

STATE_NAME = "hwa"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
MARK = "d95f154a80c148ea963579808d32e1d6"


@pytest.fixture
def gh(tmp_path, monkeypatch):
    """Поддельный gh: вызывает пишет в журнал, отвечает телом из файла; сети нет."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log, out = tmp_path / "gh.log", tmp_path / "gh.out"
    out.write_text("{}", encoding="utf-8")
    (bin_dir / "gh").write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$*" >> "$STAGE_GH_LOG"\n'
        '[ -n "$STAGE_GH_SLEEP" ] && sleep "$STAGE_GH_SLEEP"\n'
        '[ -n "$STAGE_GH_STDERR" ] && printf \'%s\\n\' "$STAGE_GH_STDERR" >&2\n'
        'cat "$STAGE_GH_OUT"\n'
        'exit "${STAGE_GH_RC:-0}"\n', encoding="utf-8")
    (bin_dir / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    for name, value in (("STAGE_GH_LOG", str(log)), ("STAGE_GH_OUT", str(out)),
                        ("STAGE_GH_RC", ""), ("STAGE_GH_SLEEP", ""), ("STAGE_GH_STDERR", "")):
        monkeypatch.setenv(name, value)
    return SimpleNamespace(log=log, out=out)


def calls(gh) -> list[str]:
    return gh.log.read_text(encoding="utf-8").splitlines() if gh.log.exists() else []


def answer(gh, body: dict) -> None:
    gh.out.write_text(json.dumps(body), encoding="utf-8")


def prs_body(*nodes: dict, aliases: bool = True) -> dict:
    repository = {f"p{i}": node for i, node in enumerate(nodes)} if aliases else {"pullRequests": {"nodes": list(nodes)}}
    return {"data": {"repository": repository}}


def pr_node(number: int, *shas: str, lines: int = 100, authored="2026-12-27T18:00:00+00:00",
            merged="2026-12-27T19:00:00Z", commits_total: int | None = None) -> dict:
    return {
        "number": number, "title": f"PR {number}", "headRefName": f"feat/pr{number}",
        "createdAt": authored, "mergedAt": merged, "additions": lines, "deletions": 0,
        "commits": {"totalCount": commits_total if commits_total is not None else len(shas),
                    "nodes": [{"commit": {"oid": sha, "authoredDate": authored}} for sha in shas]},
    }


def state_dir(name: str = STATE_NAME) -> Path:
    folder = Path(os.environ["XDG_STATE_HOME"]) / "hw-review" / name
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def write_receipt(state: Path, sha: str, verdict="accept", reviewed_at="2026-12-27T18:10:00+00:00",
                  schema=1, answer: str | None = None) -> None:
    word = "ПРИНЯТО" if verdict == "accept" else "ВОЗВРАТ"
    finding = "" if verdict == "accept" else "1. `x.py:3` · **блокирующая** · падение\n"
    record = {"schema": schema, "sha": sha, "verdict": verdict, "verdict_text": word,
              "answer": answer if answer is not None else f"ВЕРДИКТ: {word}\nSHA: {sha}\n{finding}",
              "reviewed_at": reviewed_at}
    (state / f"{sha}.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")


def write_broken_receipt(state: Path, sha: str) -> None:
    (state / f"{sha}.json").write_text("{обрыв", encoding="utf-8")


def add_mark(state: Path, sha: str, name: str = MARK) -> None:
    folder = state / "returns" / sha
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(sha, encoding="utf-8")


def run(argv: list[str]) -> tuple[int, str, str, list[dict] | None]:
    stdout, stderr = StringIO(), StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = stage_report.main(argv)
    rows = json.loads(stdout.getvalue()) if "--json" in argv else None
    return code, stdout.getvalue(), stderr.getvalue(), rows


def tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest.update(str(path.relative_to(root)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


# --- валидация аргументов до запроса -----------------------------------------------------------------


def test_repo_shape_is_checked_before_any_request(gh):
    for bad in ("hollywool-agents", "a/b/c", "own er/name", "–/–", "x/"):
        code, _, err, _ = run(["--repo", bad, "--prs", "1"])
        assert code == 2 and "owner/name" in err and "--repo" in err, bad
    assert calls(gh) == []  # запрос не делался вовсе


def test_prs_must_be_positive_integers(gh):
    for bad in ("12,x", "1195,,1198", "-3", "3.5"):
        code, _, err, _ = run(["--prs", bad])
        assert code == 2 and "не целые положительные номера PR" in err, bad
    assert calls(gh) == []


def test_prs_rejects_non_ascii_digits_and_zero(gh):
    # только цифры ASCII и номера больше нуля: ² и 0 — отказ в одну строку, код 2
    for bad in ("²", "0", "00", "1,²", "١٠١", "0,101"):
        code, out, err, _ = run(["--prs", bad])
        assert (code, out) == (2, ""), bad
        assert len(err.splitlines()) == 1 and "не целые положительные номера PR" in err, bad
    assert calls(gh) == []


# --- graphql: переменные, отказы, таймаут, частичный ответ ---------------------------------------------


def test_graphql_gets_numbers_and_repo_by_variables_and_prs_beats_last(gh):
    answer(gh, prs_body(pr_node(101, SHA_A), pr_node(102, SHA_B)))
    code, _out, err, rows = run(["--repo", "Vostos007/hollywool-agents", "--prs", "101,102",
                                 "--last", "5", "--state-name", STATE_NAME, "--json"])
    assert code == 0 and not err
    logged = " ".join(calls(gh))
    assert "-f owner=Vostos007" in logged and "-f name=hollywool-agents" in logged
    assert "p0:pullRequest(number:$n0)" in logged and "pullRequests(states:MERGED" not in logged
    assert "-F n0=101" in logged and "-F n1=102" in logged
    assert "number:101" not in logged and "number:102" not in logged  # номера не склеены в текст
    assert [r["pr"] for r in rows] == [101, 102]  # порядок --prs сохранён


def test_gh_refusal_is_one_stderr_line_with_code_2(gh, monkeypatch):
    monkeypatch.setenv("STAGE_GH_RC", "1")
    monkeypatch.setenv("STAGE_GH_STDERR", "gh: authentication failed TOKEN=/home/owner/secret")
    code, out, err, _ = run(["--prs", "101", "--state-name", STATE_NAME])
    assert code == 2 and "gh api graphql" in err and err.count("\n") == 1
    assert "Traceback" not in err and "secret" not in err and "/home/" not in err
    assert out == ""


def test_gh_timeout_is_one_stderr_line_with_code_2(gh, monkeypatch):
    monkeypatch.setenv("STAGE_GH_SLEEP", "1")
    monkeypatch.setattr(stage_report, "GH_TIMEOUT_S", 0.2)
    code, _, err, _ = run(["--prs", "101", "--state-name", STATE_NAME])
    assert code == 2 and "таймаут" in err and "Traceback" not in err


def test_partial_response_with_errors_refuses(gh):
    answer(gh, {"data": {"repository": {"p0": None}}, "errors": [{"message": "x"}]})
    code, _, err, _ = run(["--prs", "101", "--state-name", STATE_NAME])
    assert code == 2 and "частичный ответ" in err


def test_null_pr_refuses_with_its_number(gh):
    answer(gh, prs_body(pr_node(101, SHA_A)))
    code, _, err, _ = run(["--prs", "101,102", "--state-name", STATE_NAME])
    assert code == 2 and "PR 102" in err


def test_last_mode_reads_pull_requests_nodes(gh):
    answer(gh, prs_body(pr_node(101, SHA_A), aliases=False))
    code, _, _err, rows = run(["--last", "1", "--state-name", STATE_NAME, "--json"])
    assert code == 0 and len(rows) == 1
    assert "pullRequests(states:MERGED,last:$last" in " ".join(calls(gh))
    gh.out.write_text(json.dumps({"data": {"repository": {"pullRequests": {"nodes": []}}}}), encoding="utf-8")
    code, out, _err, _ = run(["--last", "1", "--state-name", STATE_NAME, "--json"])
    assert code == 0 and out.strip() == "[]"  # пустой ответ — не отказ


# --- строка PR: числа и ключи -------------------------------------------------------------------------


def test_json_rows_keep_the_draft_keys_and_numbers(gh):
    state = state_dir()
    write_receipt(state, SHA_A, "accept", "2026-12-27T18:10:00+00:00")
    write_receipt(state, SHA_B, "return", "2026-12-27T19:10:00+00:00")
    add_mark(state, SHA_B)
    write_receipt(state, SHA_C, "accept", "2026-12-27T19:20:00+00:00")
    write_receipt(state, SHA_D, "accept", "2026-12-27T20:10:00+00:00")
    answer(gh, prs_body(
        pr_node(1, SHA_A, lines=100, authored="2026-12-27T18:00:00+00:00", merged="2026-12-27T19:00:00Z"),
        pr_node(2, SHA_B, SHA_C, lines=300, authored="2026-12-27T19:00:00+00:00", merged="2026-12-27T20:00:00Z"),
        pr_node(3, SHA_D, lines=600, authored="2026-12-27T20:00:00+00:00", merged="2026-12-27T21:00:00Z")))
    code, _out, err, rows = run(["--prs", "1,2,3", "--state-name", STATE_NAME, "--json"])
    assert code == 0 and not err
    assert rows == [
        {"pr": 1, "lines": 100, "reviews": 1, "returns": 0, "receipts_broken": 0, "truncated_commits": False,
         "to_first_review_min": 10.0, "loop_min": 0.0, "to_merge_min": 50.0, "total_min": 60.0},
        {"pr": 2, "lines": 300, "reviews": 2, "returns": 1, "receipts_broken": 0, "truncated_commits": False,
         "to_first_review_min": 10.0, "loop_min": 10.0, "to_merge_min": 40.0, "total_min": 60.0},
        {"pr": 3, "lines": 600, "reviews": 1, "returns": 0, "receipts_broken": 0, "truncated_commits": False,
         "to_first_review_min": 10.0, "loop_min": 0.0, "to_merge_min": 50.0, "total_min": 60.0},
    ]


def test_state_name_selects_the_folder_and_default_is_hollywool_agents(gh):
    write_receipt(state_dir("other"), SHA_A, "accept")
    answer(gh, prs_body(pr_node(101, SHA_A)))
    code, _, _, rows = run(["--prs", "101", "--state-name", "other", "--json"])
    assert code == 0 and rows[0]["reviews"] == 1
    write_receipt(state_dir("hollywool-agents"), SHA_A, "accept")
    code, _, _, rows = run(["--prs", "101", "--json"])
    assert code == 0 and rows[0]["reviews"] == 1


# --- возвраты: квитанции, отметки, повторная квитанция ПРИНЯТО ----------------------------------------


def test_repeated_accept_receipt_does_not_erase_a_preserved_return(gh):
    state = state_dir()
    write_receipt(state, SHA_A, "accept")          # прежний ВОЗВРАТ стёрт квитанцией ПРИНЯТО…
    add_mark(state, SHA_A)                          # …но отметка возврата сохранилась
    write_receipt(state, SHA_B, "accept")           # без отметки возврата нет
    write_receipt(state, SHA_C, "return")           # квитанция ВОЗВРАТ без отметки тоже считается
    add_mark(state, SHA_D)
    add_mark(state, SHA_D, "e95f154a80c148ea963579808d32e1d6")  # два возврата одного коммита
    write_receipt(state, SHA_D, "accept")           # стёрты обе квитанции ВОЗВРАТ
    answer(gh, prs_body(pr_node(101, SHA_A, SHA_B, SHA_C, SHA_D, commits_total=4)))
    code, _, _, rows = run(["--prs", "101", "--state-name", STATE_NAME, "--json"])
    assert code == 0
    assert rows[0]["returns"] == 1 + 0 + 1 + 2


def test_receipts_and_marks_are_read_by_hw_review_rules(gh):
    state = state_dir()
    write_receipt(state, SHA_A, schema=2)                 # чужая схема — не квитанция
    write_receipt(state, SHA_B, "return")                 # старая: ответ принимает, verdict — return
    (state / f"{SHA_B}.json").write_text(json.dumps(
        {"schema": 1, "sha": SHA_B, "verdict": "return", "verdict_text": "ВОЗВРАТ",
         "answer": "ВЕРДИКТ: ПРИНЯТО с заметками\nSHA: " + SHA_B + "\n",
         "reviewed_at": "2026-12-27T18:10:00+00:00"}), encoding="utf-8")
    add_mark(state, SHA_C, "недописанный-tmp")            # имя не uuid4.hex — не отметка
    add_mark(state, SHA_C, MARK + "0")
    write_receipt(state, SHA_C, "return")
    write_receipt(state, SHA_D, "accept")
    add_mark(state, SHA_D, "not-a-uuid4-hex-name")
    answer(gh, prs_body(pr_node(101, SHA_A, SHA_B, SHA_C, SHA_D, commits_total=4)))
    code, _, _, rows = run(["--prs", "101", "--state-name", STATE_NAME, "--json"])
    assert code == 0
    assert rows[0]["reviews"] == 3              # схема 2 не считается, три годные квитанции
    assert rows[0]["returns"] == 0 + 1 + 0      # sha B: ответ старой квитанции принимает


def test_accepting_title_with_a_blocking_finding_is_a_return(gh):
    state = state_dir()
    blocking = "ВЕРДИКТ: ПРИНЯТО\nSHA: {}\n1. `x.py:3` · **блокирующая** · падение"
    for sha, verdict in ((SHA_A, "return"), (SHA_B, "accept")):  # B: accept вопреки ответу — негодная
        (state / f"{sha}.json").write_text(json.dumps(
            {"schema": 1, "sha": sha, "verdict": verdict, "verdict_text": "ПРИНЯТО",
             "answer": blocking.format(sha), "reviewed_at": "2026-12-27T18:10:00+00:00"}), encoding="utf-8")
    (state / f"{SHA_C}.json").write_text("{обрыв", encoding="utf-8")
    answer(gh, prs_body(pr_node(101, SHA_A, SHA_B, SHA_C, commits_total=3)))
    code, _, _, rows = run(["--prs", "101", "--state-name", STATE_NAME, "--json"])
    assert code == 0
    assert (rows[0]["reviews"], rows[0]["returns"], rows[0]["receipts_broken"]) == (1, 1, 2)


# --- сводка: возвраты без годной квитанции ------------------------------------------------------------


def test_mark_without_receipt_counts_in_returns_and_groups(gh):
    state = state_dir()
    add_mark(state, SHA_A)                            # отметка возврата жива, квитанция пропала
    write_receipt(state, SHA_B, "accept")             # обычный PR с одного круга
    answer(gh, prs_body(pr_node(101, SHA_A, lines=100), pr_node(102, SHA_B, lines=200)))
    code, out, _err, _ = run(["--prs", "101,102", "--state-name", STATE_NAME])
    assert code == 0
    header = out.splitlines()[0]
    assert "PR 2" in header and "| с квитанциями 1 |" in header
    assert "| с первого раза 1 |" in header          # только PR 102: у 101 нет годной квитанции
    assert "| возвратов 1 |" in header and header.endswith("| 3+ возврата 0")
    assert "PR без квитанций 101" in out
    small = next(l for l in out.splitlines() if l.startswith("до 150"))
    assert small.split() == ["до", "150", "строк", "1", "0.00", "-"]  # 101 в группе, времени нет


def test_mark_with_broken_receipt_counts_and_is_not_first_time(gh):
    state = state_dir()
    write_broken_receipt(state, SHA_A)                # квитанция негодна, отметка возврата жива
    add_mark(state, SHA_A)
    write_receipt(state, SHA_B, "accept")
    answer(gh, prs_body(pr_node(101, SHA_A, lines=100), pr_node(102, SHA_B, lines=200)))
    code, out, _err, _ = run(["--prs", "101,102", "--state-name", STATE_NAME])
    assert code == 0
    header = out.splitlines()[0]
    assert "PR 2" in header and "| с квитанциями 1 |" in header
    assert "| с первого раза 1 |" in header          # 101 с негодной квитанцией — не «с первого раза»
    assert "| возвратов 1 |" in header
    assert "негодные квитанции 101" in out


# --- неполные данные и группировка по размеру в тексте ------------------------------------------------


def test_text_output_shows_incomplete_data(gh):
    state = state_dir()
    write_broken_receipt(state, SHA_B)
    answer(gh, prs_body(pr_node(101, SHA_A, *(f"{i:040x}" for i in range(99)), commits_total=101), pr_node(102, SHA_B)))
    code, out, _err, _ = run(["--prs", "101,102", "--state-name", STATE_NAME])
    assert code == 0
    assert "неполные данные:" in out
    assert "PR без квитанций 101" in out
    assert "негодные квитанции 102" in out
    assert "больше 100 коммитов 101" in out


def test_text_output_groups_prs_by_size(gh):
    state = state_dir()
    for sha, lines, returns in ((SHA_A, 100, 0), (SHA_B, 140, 4), (SHA_C, 300, 4), (SHA_D, 600, 4)):
        write_receipt(state, sha, "accept", "2026-12-27T18:10:00+00:00")
        if returns:
            for i in range(returns):
                add_mark(state, sha, f"{i:032x}")
    answer(gh, prs_body(pr_node(101, SHA_A, lines=100), pr_node(102, SHA_B, lines=140),
                        pr_node(103, SHA_C, lines=300), pr_node(104, SHA_D, lines=600)))
    code, out, _err, _ = run(["--prs", "101,102,103,104", "--state-name", STATE_NAME])
    assert code == 0
    lines = [l for l in out.splitlines() if l.startswith(("до 150", "150–499", "от 500"))]
    assert lines == [
        "до 150 строк        2          0.50               0.0",
        "150–499 строк       1          1.00               0.0",
        "от 500 строк        1          1.00               0.0",
    ]


# --- правки предпроверки -------------------------------------------------------------------------------


def test_size_bucket_boundaries(gh):
    state = state_dir()
    for sha in (SHA_A, SHA_B, SHA_C, SHA_D):
        write_receipt(state, sha, "accept", "2026-12-27T18:10:00+00:00")
    answer(gh, prs_body(pr_node(101, SHA_A, lines=149), pr_node(102, SHA_B, lines=150),
                        pr_node(103, SHA_C, lines=499), pr_node(104, SHA_D, lines=500)))
    code, out, _err, _ = run(["--prs", "101,102,103,104", "--state-name", STATE_NAME])
    assert code == 0
    buckets = {line.split()[0]: line.split()[-3] for line in out.splitlines()
               if line.startswith(("до 150", "150–499", "от 500"))}
    # ровно 150 — в «150–499»; 499 — там же; 500 — в «от 500»
    assert buckets == {"до": "1", "150–499": "2", "от": "1"}


def test_last_range_prs_duplicates_and_state_name_are_checked_before_request(gh):
    for bad in ("0", "-1", "101", "100000"):
        code, _, err, _ = run(["--last", bad, "--state-name", STATE_NAME])
        assert code == 2 and "--last" in err and bad in err, bad
    assert calls(gh) == []  # отказ до запроса
    for bad in ("a/b", "..", ".", "/etc", ""):
        code, _, err, _ = run(["--prs", "1", "--state-name", bad])
        assert code == 2 and "--state-name" in err, bad
    assert calls(gh) == []
    answer(gh, prs_body(pr_node(101, SHA_A)))
    code, _, err, rows = run(["--prs", "101,101,101", "--state-name", STATE_NAME, "--json"])
    assert code == 0 and not err and len(rows) == 1  # повтор номера считается один раз


def test_empty_prs_argument_refuses_instead_of_silently_using_last(gh):
    answer(gh, prs_body(pr_node(101, SHA_A), aliases=False))
    code, _, err, _ = run(["--prs", "", "--state-name", STATE_NAME])
    assert code == 2 and "--prs" in err
    assert calls(gh) == []


def test_pr_rejects_commit_oid_not_40_lowercase_hex(gh):
    state_dir()
    for oid in ("a" * 39, "a" * 41, "A" * 40, "g" * 40, "0123456789abcdef0123456789abcdefgh"):
        answer(gh, prs_body(pr_node(101, oid)))
        code, _, err, _ = run(["--prs", "101", "--state-name", STATE_NAME])
        assert code == 2 and "PR 101" in err and "oid" in err, oid
        assert len(err.splitlines()) == 1 and "Traceback" not in err, oid
    assert calls(gh)  # проверка формы — после ответа graphql


def test_malformed_pr_refuses_with_number_without_traceback(gh):
    state_dir()
    no_commits = pr_node(101, SHA_A)
    no_commits["commits"] = None
    answer(gh, prs_body(no_commits))
    code, _, err, _ = run(["--prs", "101", "--state-name", STATE_NAME])
    assert code == 2 and "PR 101" in err and "Traceback" not in err

    null_node = pr_node(102, SHA_A)
    null_node["commits"]["nodes"] = [None]
    answer(gh, prs_body(null_node))
    code, _, err, _ = run(["--prs", "102", "--state-name", STATE_NAME])
    assert code == 2 and "PR 102" in err and "Traceback" not in err

    answer(gh, prs_body(pr_node(103)))  # PR без коммитов в ответе
    code, _, err, _ = run(["--prs", "103", "--state-name", STATE_NAME])
    assert code == 2 and "PR 103" in err and "Traceback" not in err

    answer(gh, prs_body(pr_node(104, SHA_A, authored="не-дата")))
    code, _, err, _ = run(["--prs", "104", "--state-name", STATE_NAME])
    assert code == 2 and "PR 104" in err and "дата" in err and "Traceback" not in err

    answer(gh, prs_body(None, aliases=False))  # null в nodes режима --last
    code, _, err, _ = run(["--last", "1", "--state-name", STATE_NAME])
    assert code == 2 and "PR" in err and "Traceback" not in err


def test_state_dir_vanishing_between_check_and_read_is_not_a_crash(gh, monkeypatch):
    state = state_dir()
    write_receipt(state, SHA_A, "accept")
    answer(gh, prs_body(pr_node(101, SHA_A)))

    def gone(self):
        raise FileNotFoundError("папка исчезла между проверкой и чтением")

    monkeypatch.setattr(Path, "iterdir", gone)
    code, _out, err, rows = run(["--prs", "101", "--state-name", STATE_NAME, "--json"])
    assert code == 0 and "Traceback" not in err
    assert rows[0]["reviews"] == 1


@pytest.mark.parametrize("change", [{"mergedAt": None}, {"number": None}, {"number": 7}, {"headRefName": None},
                                    {"commits": {"totalCount": 2, "nodes": [{"commit": {
                                        "oid": SHA_A, "authoredDate": "2026-12-27T18:00:00Z"}}]}}])
def test_incomplete_pr_is_refused_in_one_line(gh, change):
    answer(gh, prs_body({**pr_node(101, SHA_A), **change}))
    code, out, err, _ = run(["--prs", "101"])
    assert (code, out) == (2, "") and len(err.splitlines()) == 1


@pytest.mark.parametrize("body", [[], None, 5, {"data": []}, {"data": None}])
def test_response_of_another_shape_is_refused(gh, body):
    answer(gh, body)
    assert run(["--prs", "101"])[0] == 2


@pytest.mark.parametrize("argv", [["--last", "abc"], ["--state-name", "/home/owner/x"], ["--repo", "/home/owner/x/y"],
                                  ["--prs", "/home/owner/x"], ["--unknown", "/home/owner/x"]])
def test_bad_arguments_are_one_line_without_the_value(gh, argv):
    code, out, err, _ = run(argv)
    assert (code, out) == (2, "") and len(err.splitlines()) == 1 and "/home" not in err


# --- общий коммит двух PR -------------------------------------------------------------------------------


@pytest.mark.parametrize("order", [(101, 102), (102, 101)])
def test_shared_commit_belongs_to_the_pr_merged_first(gh, order):
    state = state_dir()
    write_receipt(state, SHA_A, "return")
    add_mark(state, SHA_A)
    nodes = {101: pr_node(101, SHA_A, merged="2026-12-27T19:00:00Z"),
             102: pr_node(102, SHA_A, SHA_B, merged="2026-12-27T20:00:00Z")}
    answer(gh, prs_body(*(nodes[n] for n in order)))
    _, _, _, rows = run(["--prs", ",".join(map(str, order)), "--state-name", STATE_NAME, "--json"])
    assert {x["pr"]: (x["reviews"], x["returns"]) for x in rows} == {101: (1, 1), 102: (0, 0)}


# --- только чтение и чистый вывод ---------------------------------------------------------------------

def test_run_touches_nothing_and_prints_no_home_paths(gh):
    state = state_dir()
    write_receipt(state, SHA_A, "accept")
    answer(gh, prs_body(pr_node(101, SHA_A)))
    root = Path(os.environ["XDG_STATE_HOME"])
    before = tree_digest(root)
    code, out, err, rows = run(["--prs", "101", "--state-name", STATE_NAME, "--json"])
    assert code == 0 and tree_digest(root) == before
    assert all(line.startswith("api graphql") for line in calls(gh))  # ничего, кроме gh, не запускалось
    for text in (out, err):
        assert str(Path.home()) not in text
    assert rows[0]["reviews"] == 1
