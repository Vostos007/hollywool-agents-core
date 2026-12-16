"""Тесты notes_debt на подставном gh: состояние задач в JSON-файле, вызовы протоколируются.

Настоящий GitHub не трогается ни в одном тесте: gh подменяется скриптом в tmp_path
(--gh или HW_NOTES_GH), который хранит задачи в JSON и пишет каждый вызов в журнал.
"""
import io
import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import notes_debt

SHA = "a" * 40
PR = 5
REPO = "OWN/REP"

TEXT_VERDICT = (
    "ВЕРДИКТ: ПРИНЯТО с заметками\n"
    f"SHA: {SHA}\n"
    "- `README.md:3` · **note** · опечатка в слове\n"
    "- `docs/guide.md:41` · **note** · пример устарел после рефакторинга\n"
)

JSON_VERDICT = json.dumps(
    {
        "verdict": "ПРИНЯТО с заметками",
        "sha": SHA,
        "reasons": ["заметки мелкие"],
        "findings": [
            {"file": "src/app.py", "line": 12, "severity": "note",
             "scenario": "лог без имени задачи", "class": "наблюдение", "evidence": ""},
            {"file": "src/app.py", "line": 77, "severity": "blocking",
             "scenario": "падение на пустом вводе", "class": "надёжность", "evidence": "rc 1"},
        ],
    }, ensure_ascii=False)

ONE_NOTE_VERDICT = (
    "ВЕРДИКТ: ПРИНЯТО с заметками\n"
    f"SHA: {SHA}\n"
    "- `x.py:8` · **note** · единственная\n"
)

FAKE_GH = r'''#!/usr/bin/env python3
"""Подставной gh: задачи в ND_STATE (JSON), каждый вызов — строка в ND_CALLS."""
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
state_path = Path(os.environ["ND_STATE"])
calls_path = Path(os.environ["ND_CALLS"])
state = json.loads(state_path.read_text(encoding="utf-8"))
with open(calls_path, "a", encoding="utf-8") as calls:
    calls.write(json.dumps(args, ensure_ascii=False) + "\n")

def save():
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

if state.get("fail"):
    sys.stderr.write("gh: имитация сбоя\n")
    sys.exit(1)

issues = state.setdefault("issues", [])
state.setdefault("labels", [])
state.setdefault("next", 1)

if args[0] == "issue" and args[1] == "list":
    mutate = state.get("mutate_on_list")
    state["lists_seen"] = state.get("lists_seen", 0) + 1
    if mutate and state["lists_seen"] >= mutate:
        for issue in issues:  # конкурент дописал чужую запись между чтениями
            issue["body"] = (issue.get("body") or "") + \
                "- [ ] `race.py:9` · гонка дописана конкурентом · PR #9 (bbbbbbb) <!-- nd:ffffffffffff -->\n"
        state["mutate_on_list"] = None
    save()
    want_open = args[args.index("--state") + 1] != "closed"
    lag = state.get("list_lag", 0)  # созданная задача не видна в списке ещё lag чтений
    hidden = {i["number"] for i in issues if i.get("lag_left", 0) > 0}
    for issue in issues:
        if issue.get("lag_left", 0) > 0:
            issue["lag_left"] -= 1
    save()
    print(json.dumps([{"number": i["number"], "body": i.get("body")}
                      for i in issues if bool(i.get("open", True)) == want_open
                      and i["number"] not in hidden
                      and i.get("label") == args[args.index("--label") + 1]]))
    if state.get("tick_after_list") == state["lists_seen"]:
        # владелец отметил пункт сразу ПОСЛЕ этого чтения (вызывающий видит старое тело)
        for issue in issues:
            issue["body"] = (issue.get("body") or "").replace("- [ ] `own.py", "- [x] `own.py")
        state["tick_after_list"] = None
        save()
elif args[0] == "label" and args[1] == "create":
    if args[2] in state["labels"]:
        sys.stderr.write("label already exists\n")
        sys.exit(1)
    state["labels"].append(args[2])
    save()
elif args[0] == "issue" and args[1] == "create":
    number = state["next"]
    state["next"] = number + 1
    issues.append({"number": number, "title": args[args.index("--title") + 1],
                   "label": args[args.index("--label") + 1],
                   "body": Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8"),
                   "open": True, "lag_left": state.get("list_lag", 0)})
    save()
    print(f"https://github.com/{args[args.index('--repo') + 1]}/issues/{number}")
elif args[0] == "issue" and args[1] == "view":
    number = int(args[2])
    found = next((i for i in issues if i["number"] == number), None)
    if state.get("view_timeout"):
        sys.stderr.write("Post https://api.github.com/graphql: context deadline exceeded\n")
        sys.exit(1)
    if found is None:
        sys.stderr.write(f"GraphQL: Could not resolve to an Issue with the number of {number}.\n")
        sys.exit(1)
    print(json.dumps({"body": found.get("body") or "",
                      "state": "OPEN" if found.get("open", True) else "CLOSED",
                      "labels": [{"name": found["label"]}] if found.get("label") else []}))
elif args[0] == "issue" and args[1] == "edit":
    number = int(args[2])
    body = Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8")
    for issue in issues:
        if issue["number"] == number:
            if state.get("lose_edits", 0) > 0:  # конкурент с другого хоста затёр запись
                state["lose_edits"] -= 1
            else:
                issue["body"] = body
            break
    else:
        sys.stderr.write(f"нет задачи #{number}\n")
        sys.exit(1)
    save()
else:
    sys.stderr.write("неизвестная команда: " + " ".join(args) + "\n")
    sys.exit(64)
'''

HANGING_VIEW_GH = r'''#!/usr/bin/env python3
"""Обёртка над подставным gh: issue view висит дольше таймаута gh_run, остальное — ND_REAL_GH."""
import os, subprocess, sys, time

if sys.argv[1:3] == ["issue", "view"]:
    time.sleep(30)
    sys.exit(1)
sys.exit(subprocess.run([os.environ["ND_REAL_GH"], *sys.argv[1:]]).returncode)
'''


@pytest.fixture
def fake(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "state.json"
    calls = tmp_path / "calls.jsonl"
    state.write_text(json.dumps({"issues": [], "labels": [], "next": 1}), encoding="utf-8")
    calls.write_text("", encoding="utf-8")
    script = bin_dir / "gh"
    script.write_text(FAKE_GH, encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("ND_STATE", str(state))
    monkeypatch.setenv("ND_CALLS", str(calls))
    monkeypatch.setenv("HW_NOTES_LOCK_DIR", str(tmp_path / "locks"))
    return types.SimpleNamespace(state=state, calls=calls, gh=str(script), tmp=tmp_path)


def state_of(fake):
    return json.loads(fake.state.read_text(encoding="utf-8"))


def calls_of(fake):
    return [json.loads(line) for line in fake.calls.read_text(encoding="utf-8").splitlines() if line]


def save_state(fake, state):
    fake.state.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def add(fake, raw, monkeypatch, *, extra=(), stdin=False):
    if stdin:
        monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
        argv = ["add", "--repo", REPO, "--pr", str(PR), "--sha", SHA, "--gh", fake.gh, "--stdin", *extra]
    else:
        path = fake.tmp / "verdict.txt"
        path.write_text(raw, encoding="utf-8")
        argv = ["add", "--repo", REPO, "--pr", str(PR), "--sha", SHA,
                "--gh", fake.gh, "--verdict-file", str(path), *extra]
    return notes_debt.main(argv)


def seed_issue(fake, number, body, *, extra=None):
    state = state_of(fake)
    issue = {"number": number, "title": notes_debt.TITLE, "label": notes_debt.LABEL,
             "body": body, "open": True}
    state["issues"].append(issue)
    if extra:
        state.update(extra)
    save_state(fake, state)
    return issue


def expected(file, line, text, pr=PR):
    key = notes_debt.note_key(file, str(line), text)
    return f"- [ ] `{file}:{line}` · {text} · PR #{pr} ({SHA[:7]}) <!-- nd:{key} -->"


# --- KEY: нормализация и обе формы находки ------------------------------------------

def test_note_key_is_first_12_hex_of_sha256():
    import hashlib
    raw = "f\x003\x00опечатка"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    assert notes_debt.note_key("f", "3", "опечатка") == digest[:12]
    assert len(notes_debt.note_key("f", "3", "опечатка")) == 12


def test_note_key_normalizes_spaces_keeps_case():
    same = notes_debt.note_key("a.py", "12", "один  два\nтри")
    assert same == notes_debt.note_key("a.py", "12", "один два три")
    # регистр значим: Foo и foo — разные идентификаторы (находка Codex)
    assert notes_debt.note_key("a.py", "12", "Use Foo") != notes_debt.note_key("a.py", "12", "Use foo")
    assert same != notes_debt.note_key("a.py", "12", "другой текст")
    assert same != notes_debt.note_key("b.py", "12", "один два три")
    assert same != notes_debt.note_key("a.py", "13", "один два три")


def test_text_and_json_forms_of_one_note_share_parts():
    text_note = {"severity": "note", "text": "- `README.md:3` · **note** · опечатка в слове"}
    json_note = {"file": "README.md", "line": 3, "severity": "note", "scenario": "",
                 "class": "текст", "evidence": "опечатка в слове"}
    parts = ("README.md", "3", "опечатка в слове")
    assert notes_debt.note_parts(text_note) == parts
    assert notes_debt.note_parts(json_note) == parts  # scenario пуст, суть — evidence


def test_text_note_with_number_and_capital_mark():
    note = {"severity": "note", "text": "2. `x.py:1` · **Заметка** · текст с двоеточием: так"}
    assert notes_debt.note_parts(note) == ("x.py", "1", "текст с двоеточием: так")


# --- add ----------------------------------------------------------------------------

def test_add_creates_issue_and_writes_each_note(fake, monkeypatch, capsys):
    assert add(fake, TEXT_VERDICT, monkeypatch) == 0
    issues = state_of(fake)["issues"]
    assert len(issues) == 1
    assert issues[0]["title"] == notes_debt.TITLE
    assert issues[0]["label"] == notes_debt.LABEL
    body = issues[0]["body"]
    assert expected("README.md", 3, "опечатка в слове") in body
    assert expected("docs/guide.md", 41, "пример устарел после рефакторинга") in body
    assert body.endswith("\n")
    out = capsys.readouterr().out
    assert "добавлено 2" in out and "уже было 0" in out and "задача #1" in out
    argvs = calls_of(fake)
    assert any(a[:2] == ["label", "create"] for a in argvs)
    assert any(a[:2] == ["issue", "create"] for a in argvs)


def test_repeated_add_writes_nothing_new(fake, monkeypatch, capsys):
    assert add(fake, TEXT_VERDICT, monkeypatch) == 0
    before = state_of(fake)["issues"][0]["body"]
    assert add(fake, TEXT_VERDICT, monkeypatch) == 0
    assert state_of(fake)["issues"][0]["body"] == before  # тело не изменилось
    assert "добавлено 0" in capsys.readouterr().out
    assert not any(a[:2] == ["issue", "edit"] for a in calls_of(fake))  # правки не было


def test_repeated_add_dedupes_by_normalized_key(fake, monkeypatch, capsys):
    spaced = TEXT_VERDICT.replace("опечатка в слове", "опечатка  в  слове")
    assert add(fake, TEXT_VERDICT, monkeypatch) == 0
    before = state_of(fake)["issues"][0]["body"]
    assert add(fake, spaced, monkeypatch) == 0  # тот же KEY после нормализации
    assert state_of(fake)["issues"][0]["body"] == before
    assert "добавлено 0, уже было 2" in capsys.readouterr().out


def test_existing_issue_found_by_label_and_reused(fake, monkeypatch, capsys):
    seed_issue(fake, 3, "Заготовка ручных заметок.\n")
    assert add(fake, TEXT_VERDICT, monkeypatch) == 0
    issues = state_of(fake)["issues"]
    assert [i["number"] for i in issues] == [3]  # новой задачи нет
    body = issues[0]["body"]
    assert body.startswith("Заготовка ручных заметок.\n")
    assert expected("README.md", 3, "опечатка в слове") in body
    assert "задача #3" in capsys.readouterr().out


def test_blocking_finding_is_not_written(fake, monkeypatch, capsys):
    assert add(fake, JSON_VERDICT, monkeypatch) == 0
    body = state_of(fake)["issues"][0]["body"]
    assert expected("src/app.py", 12, "лог без имени задачи") in body  # суть — scenario
    assert "77" not in body and "падение на пустом вводе" not in body
    assert "добавлено 1" in capsys.readouterr().out


def test_verdict_without_notes_touches_no_github(fake, monkeypatch, capsys):
    assert add(fake, f"ВЕРДИКТ: ПРИНЯТО\nSHA: {SHA}\n", monkeypatch) == 0
    out = capsys.readouterr()
    assert "заметок нет" in out.out
    assert calls_of(fake) == []  # без обращения к GitHub
    assert state_of(fake)["issues"] == []


def test_answer_without_verdict_rc2(fake, monkeypatch, capsys):
    assert add(fake, "просто текст без вердикта", monkeypatch) == 2
    err = capsys.readouterr().err
    assert "разбор" in err
    assert calls_of(fake) == []


def test_missing_verdict_file_rc2(fake, monkeypatch, capsys):
    rc = notes_debt.main(["add", "--repo", REPO, "--pr", str(PR), "--sha", SHA,
                          "--gh", fake.gh, "--verdict-file", str(fake.tmp / "нет")])
    assert rc == 2
    assert "не читается" in capsys.readouterr().err


def test_stdin_source(fake, monkeypatch, capsys):
    assert add(fake, TEXT_VERDICT, monkeypatch, stdin=True) == 0
    assert expected("README.md", 3, "опечатка в слове") in state_of(fake)["issues"][0]["body"]
    assert "добавлено 2" in capsys.readouterr().out


def test_hw_notes_gh_env_selects_fake(fake, monkeypatch, capsys):
    monkeypatch.setenv("HW_NOTES_GH", fake.gh)  # без --gh
    path = fake.tmp / "verdict.txt"
    path.write_text(TEXT_VERDICT, encoding="utf-8")
    rc = notes_debt.main(["add", "--repo", REPO, "--pr", str(PR), "--sha", SHA,
                          "--verdict-file", str(path)])
    assert rc == 0
    assert len(state_of(fake)["issues"]) == 1


def test_several_open_issues_takes_smallest(fake, monkeypatch, capsys):
    seed_issue(fake, 9, "девятая\n")
    seed_issue(fake, 4, "четвёртая\n")
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0
    captured = capsys.readouterr()
    out, err = captured.out, captured.err
    assert "задача #4" in out
    assert "наименьшую #4" in err
    issues = {i["number"]: i["body"] for i in state_of(fake)["issues"]}
    assert expected("x.py", 8, "единственная") in issues[4]
    assert issues[9] == "девятая\n"  # в другую задачу ничего не попало


def test_overflow_rc3_and_body_unchanged(fake, monkeypatch, capsys):
    pad = "<!-- " + "p" * 60040 + " -->\n"
    seed_issue(fake, 11, pad)
    assert add(fake, TEXT_VERDICT, monkeypatch) == 3
    out = capsys.readouterr()
    assert "переполнена" in out.err
    assert state_of(fake)["issues"][0]["body"] == pad  # тело не изменилось
    assert not any(a[:2] == ["issue", "edit"] for a in calls_of(fake))


def test_race_retry_writes_after_reread(fake, monkeypatch, capsys):
    seed_issue(fake, 4, "начало\n", extra={"mutate_on_list": 2})
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0
    body = state_of(fake)["issues"][0]["body"]
    assert "гонка дописана конкурентом" in body  # чужая запись учтена при перечитывании
    assert expected("x.py", 8, "единственная") in body
    assert "добавлено 1" in capsys.readouterr().out
    lists = [a for a in calls_of(fake) if a[:2] == ["issue", "list"]]
    assert len(lists) >= 3  # чтение, перечитывание, повторная попытка
    assert [a for a in calls_of(fake) if a[:2] == ["issue", "edit"]]


def test_list_lag_after_create_makes_one_issue(fake, monkeypatch, capsys):
    """Список GitHub не показывает только что созданную задачу: вторая не создаётся (27.11)."""
    state = state_of(fake)
    state["list_lag"] = 5
    fake.state.write_text(json.dumps(state), encoding="utf-8")
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0
    issues = state_of(fake)["issues"]
    assert len(issues) == 1
    assert expected("x.py", 8, "единственная") in issues[0]["body"]
    assert "добавлено 1" in capsys.readouterr().out


def test_second_add_while_list_lags_uses_same_issue(fake, monkeypatch, capsys):
    """Второй add через секунды (список ещё не показал новую задачу, первая запись второго
    затёрта): вторая задача не создаётся, запись повторяется в ту же."""
    state = state_of(fake)
    state["list_lag"] = 5
    fake.state.write_text(json.dumps(state), encoding="utf-8")
    two = ONE_NOTE_VERDICT + "- `y.py:2` · **note** · вторая\n"
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0
    state = state_of(fake)
    state["lose_edits"] = 1
    fake.state.write_text(json.dumps(state), encoding="utf-8")
    assert add(fake, two, monkeypatch) == 0
    issues = state_of(fake)["issues"]
    assert len(issues) == 1 and expected("y.py", 2, "вторая") in issues[0]["body"]


def test_remembered_issue_without_label_is_not_used(fake, monkeypatch, capsys):
    """С запомненной задачи сняли метку: заметка уходит в новую задачу с меткой, а не в неё."""
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0
    state = state_of(fake)
    state["issues"][0]["label"] = None
    fake.state.write_text(json.dumps(state), encoding="utf-8")
    two = ONE_NOTE_VERDICT.replace("единственная", "вторая")
    assert add(fake, two, monkeypatch) == 0
    issues = state_of(fake)["issues"]
    assert len(issues) == 2 and issues[1]["label"] == notes_debt.LABEL
    assert expected("x.py", 8, "вторая") in issues[1]["body"]


def test_remembered_issue_deleted_creates_new(fake, monkeypatch, capsys):
    """Запомненную задачу удалили (view падает): add создаёт новую, а не падает."""
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0
    state = state_of(fake)
    state["issues"] = []
    fake.state.write_text(json.dumps(state), encoding="utf-8")
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0
    issues = state_of(fake)["issues"]
    assert len(issues) == 1 and expected("x.py", 8, "единственная") in issues[0]["body"]


def test_remembered_issue_view_timeout_does_not_create_second(fake, monkeypatch, capsys):
    """Список отстаёт, а чтение запомненной задачи упало по таймауту: вторая задача не
    создаётся, add сообщает сбой (это не «задачи нет»)."""
    state = state_of(fake)
    state["list_lag"] = 5
    fake.state.write_text(json.dumps(state), encoding="utf-8")
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0
    state = state_of(fake)
    state["view_timeout"] = True
    fake.state.write_text(json.dumps(state), encoding="utf-8")
    assert add(fake, ONE_NOTE_VERDICT.replace("единственная", "вторая"), monkeypatch) == 1
    assert len(state_of(fake)["issues"]) == 1


def test_deleted_marker_taken_from_stderr_not_gh_argv(fake, monkeypatch, capsys):
    """Признак удалённой задачи сверяется по stderr gh, а не по всей строке GhError с argv
    (#639): путь к gh содержит текст признака, чтение задачи падает по таймауту (argv[0]
    попадает в текст исключения, stderr пуст) — второй задачи не создаётся."""
    state = state_of(fake)
    state["list_lag"] = 5  # созданная задача не видна в списке: add читает её по номеру
    fake.state.write_text(json.dumps(state), encoding="utf-8")
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0  # задача #1 создана и запомнена
    marker_dir = fake.tmp / "gh (Could not resolve to an Issue)"
    marker_dir.mkdir()
    hanging = marker_dir / "gh"
    hanging.write_text(HANGING_VIEW_GH, encoding="utf-8")
    hanging.chmod(0o755)
    monkeypatch.setenv("ND_REAL_GH", fake.gh)
    monkeypatch.setattr(notes_debt, "GH_TIMEOUT_S", 0.5)  # таймаут раньше сна обёртки
    two = ONE_NOTE_VERDICT.replace("единственная", "вторая")
    path = fake.tmp / "verdict2.txt"
    path.write_text(two, encoding="utf-8")
    rc = notes_debt.main(["add", "--repo", REPO, "--pr", str(PR), "--sha", SHA,
                          "--gh", str(hanging), "--verdict-file", str(path)])
    assert rc == 1  # сбой чтения — не «задачи нет»: add падает
    assert len(state_of(fake)["issues"]) == 1  # второй задачи нет


def test_blocking_lines_are_reported_not_silent(fake, monkeypatch, capsys):
    """Строка со словом «вердикт» уходит в блокирующие: в долг не пишется, но об этом сказано."""
    raw = ONE_NOTE_VERDICT + "- `z.py:3` · **note** · старый якорь вердикта\n"
    assert add(fake, raw, monkeypatch) == 0
    err = capsys.readouterr().err
    assert "блокирующих 1 — в долг не пишутся" in err and "z.py:3" in err


# --- count --------------------------------------------------------------------------

def test_count_open_and_checked(fake, monkeypatch, capsys):
    key1 = notes_debt.note_key("a.py", "1", "первая")
    key2 = notes_debt.note_key("b.py", "2", "вторая")
    key3 = notes_debt.note_key("c.py", "3", "разобрана")
    body = (
        f"- [ ] `a.py:1` · первая · PR #1 (aaaaaaa) <!-- nd:{key1} -->\n"
        f"- [ ] `b.py:2` · вторая · PR #2 (bbbbbbb) <!-- nd:{key2} -->\n"
        f"- [x] `c.py:3` · разобрана · PR #3 (ccccccc) <!-- nd:{key3} -->\n"
        "- [ ] `d.py:4` · без маркера · PR #4 (ddddddd)\n"
        "просто слово nd: в прозе\n"
    )
    seed_issue(fake, 7, body)
    assert notes_debt.main(["count", "--repo", REPO, "--gh", fake.gh]) == 0
    assert capsys.readouterr().out.strip() == "2"
    assert notes_debt.main(["count", "--repo", REPO, "--json", "--gh", fake.gh]) == 0
    assert json.loads(capsys.readouterr().out) == {"open": 2, "issue": 7}


def test_count_without_issue_is_zero_and_creates_nothing(fake, monkeypatch, capsys):
    assert notes_debt.main(["count", "--repo", REPO, "--json", "--gh", fake.gh]) == 0
    assert json.loads(capsys.readouterr().out) == {"open": 0, "issue": None}
    assert state_of(fake)["issues"] == []  # задачу count не создаёт
    assert len(calls_of(fake)) == 1  # только чтение списка
    assert calls_of(fake)[0][:2] == ["issue", "list"]


# --- сбой gh ------------------------------------------------------------------------

def test_gh_failure_is_nonzero_for_add_and_count(fake, monkeypatch, capsys):
    state = state_of(fake)
    state["fail"] = True
    save_state(fake, state)
    assert add(fake, TEXT_VERDICT, monkeypatch) == 1
    assert notes_debt.main(["count", "--repo", REPO, "--json", "--gh", fake.gh]) == 1
    err = capsys.readouterr().err
    assert "gh" in err
    assert state_of(fake)["issues"] == []


# --- круг 2 (возврат Codex): гонки, закрытая задача, регистр ---------------------------

def test_case_differing_notes_both_written(fake, monkeypatch, capsys):
    raw = (f"ВЕРДИКТ: ПРИНЯТО с заметками\nSHA: {SHA}\n"
           "- `a.py:3` · **note** · Use Foo\n- `a.py:3` · **note** · Use foo\n")
    assert add(fake, raw, monkeypatch) == 0
    body = state_of(fake)["issues"][0]["body"]
    assert expected("a.py", 3, "Use Foo") in body and expected("a.py", 3, "Use foo") in body


def test_overwritten_write_is_detected_and_repeated(fake, monkeypatch, capsys):
    seed_issue(fake, 4, "начало\n", extra={"lose_edits": 1})
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0
    assert expected("x.py", 8, "единственная") in state_of(fake)["issues"][0]["body"]
    assert len([a for a in calls_of(fake) if a[:2] == ["issue", "edit"]]) == 2


def test_always_overwritten_is_rc4_not_silent(fake, monkeypatch, capsys):
    seed_issue(fake, 4, "начало\n", extra={"lose_edits": 99})
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 4
    assert "не записаны" in capsys.readouterr().err


def test_closed_issue_keys_count_as_already_there(fake, monkeypatch, capsys):
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0
    state = state_of(fake)
    state["issues"][0]["open"] = False  # владелец закрыл задачу долга
    save_state(fake, state)
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0
    assert len(state_of(fake)["issues"]) == 1  # новой задачи с той же заметкой нет
    assert "добавлено 0, уже было 1" in capsys.readouterr().out


def test_parallel_adds_on_one_host_keep_both_notes(fake, monkeypatch):
    """Два add одного репозитория одновременно (два ревью): замок ставит их в очередь,
    обе заметки на месте (находка Codex: второй затирал первого)."""
    import os
    import subprocess
    script = Path(notes_debt.__file__)
    procs = []
    for i in range(2):
        verdict = fake.tmp / f"v{i}.txt"
        verdict.write_text(f"ВЕРДИКТ: ПРИНЯТО с заметками\nSHA: {SHA}\n"
                           f"- `p{i}.py:1` · **note** · заметка {i}\n", encoding="utf-8")
        procs.append(subprocess.Popen(
            [sys.executable, str(script), "add", "--repo", REPO, "--pr", str(PR), "--sha", SHA,
             "--gh", fake.gh, "--verdict-file", str(verdict)], env=dict(os.environ),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
    results = [p.communicate(timeout=120) for p in procs]
    assert [p.returncode for p in procs] == [0, 0], results
    issues = state_of(fake)["issues"]
    assert len(issues) == 1
    assert expected("p0.py", 1, "заметка 0") in issues[0]["body"]
    assert expected("p1.py", 1, "заметка 1") in issues[0]["body"]


def test_busy_lock_is_rc1(fake, monkeypatch, capsys):
    import fcntl
    lock_dir = fake.tmp / "locks"
    lock_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("HW_NOTES_LOCK_TIMEOUT", "0.3")
    with open(lock_dir / "own__rep.lock", "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 1
    assert "занята" in capsys.readouterr().err
    assert state_of(fake)["issues"] == []


# --- круг 3 (второй возврат Codex): регистр репо в замке, отметка владельца ------------

def test_lock_name_ignores_repo_case(fake, monkeypatch, capsys):
    import fcntl
    lock_dir = fake.tmp / "locks"
    lock_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("HW_NOTES_LOCK_TIMEOUT", "0.3")
    with open(lock_dir / "own__rep.lock", "a+") as held:  # замок, взятый для «own/rep»
        fcntl.flock(held, fcntl.LOCK_EX)
        assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 1  # add для «OWN/REP» ждёт его же
    assert "занята" in capsys.readouterr().err


def test_owner_tick_between_read_and_write_survives(fake, monkeypatch, capsys):
    own = "- [ ] `own.py:1` · старая заметка · PR #1 (ccccccc) <!-- nd:eeeeeeeeeeee -->\n"
    seed_issue(fake, 4, own, extra={"tick_after_list": 2})  # после чтения открытых, до записи
    assert add(fake, ONE_NOTE_VERDICT, monkeypatch) == 0
    body = state_of(fake)["issues"][0]["body"]
    assert "- [x] `own.py:1`" in body  # отметка владельца не затёрта
    assert expected("x.py", 8, "единственная") in body
