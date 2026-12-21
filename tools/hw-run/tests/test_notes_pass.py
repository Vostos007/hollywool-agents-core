"""Разбор долга заметок (notes_pass, TruthSource #190) — только внешнее поведение.

gh и модель подставные скрипты: задачи и PR — в JSON-состоянии, каждый вызов —
строка в журнале, модель пишет argv/stdin/env в журнал и правит файлы по
сценарию из состояния. git ходит только в песочнице tmp_path (bare-репозиторий
для clone/push), сети нет. Реестр проверяется на настоящем
config/regular-duties.yaml (только чтение).
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_duties  # noqa: E402
import notes_debt  # noqa: E402
import notes_pass  # noqa: E402

REPO = "OWN/REP"
GIT_ID = ["-c", "user.name=Проверка", "-c", "user.email=proverka@example.invalid"]

FAKE_GH = r'''#!/usr/bin/env python3
"""Подставной gh: задачи и PR в NS_STATE (JSON), каждый вызов — строка в NS_CALLS."""
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
state_path = Path(os.environ["NS_STATE"])
calls_path = Path(os.environ["NS_CALLS"])
state = json.loads(state_path.read_text(encoding="utf-8"))
with open(calls_path, "a", encoding="utf-8") as calls:
    calls.write(json.dumps(args, ensure_ascii=False) + "\n")

def save():
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

def opt(name, default=None):
    return args[args.index(name) + 1] if name in args else default

if state.get("fail"):
    sys.stderr.write("gh: имитация сбоя\n")
    sys.exit(1)

cmd = args[0]
if cmd == "search" and args[1] == "issues":
    owner = opt("--owner")
    out = [{"number": i["number"],
            "repository": {"nameWithOwner": owner + "/" + i["repo"]}}
           for i in state.get("search", []) if i.get("open", True)]
    print(json.dumps(out))
elif cmd == "issue" and args[1] == "list":
    repo = opt("--repo")
    want_open = opt("--state") != "closed"
    label = opt("--label")
    issues = [i for i in state.setdefault("issues", [])
              if i["repo"] == repo and i["label"] == label
              and bool(i.get("open", True)) == want_open]
    seen = state.get("issue_lists_seen", 0) + 1
    state["issue_lists_seen"] = seen
    mutate = state.get("mutate_on_issue_list")
    if mutate and seen >= mutate:  # конкурент дописал чужую запись между чтениями
        for i in issues:
            i["body"] = (i.get("body") or "") + \
                "- [ ] `race.py:1` · чужая запись конкурента · PR #9 (abcdef0) <!-- nd:ffffffffff01 -->\n"
        state["mutate_on_issue_list"] = None
    save()
    print(json.dumps([{"number": i["number"], "body": i.get("body")} for i in issues]))
elif cmd == "issue" and args[1] == "edit":
    number = int(args[2])
    repo = opt("--repo")
    body = Path(opt("--body-file")).read_text(encoding="utf-8")
    for i in state["issues"]:
        if i["number"] == number and i["repo"] == repo:
            if state.get("lose_edits", 0) > 0:  # конкурент затирает запись
                state["lose_edits"] -= 1
            else:
                i["body"] = body
            break
    else:
        sys.stderr.write("нет задачи\n")
        sys.exit(1)
    save()
    print("")
elif cmd == "pr" and args[1] == "list":
    repo = opt("-R") or opt("--repo")
    st = opt("--state")
    label = opt("--label")
    prs = [p for p in state.setdefault("prs", [])
           if p["repo"] == repo and p["label"] == label and p.get("state") == st]
    fields = opt("--json")
    save()
    if "body" in fields:
        print(json.dumps([{"number": p["number"], "body": p.get("body")} for p in prs]))
    else:
        print(json.dumps([{"number": p["number"]} for p in prs]))
elif cmd == "pr" and args[1] == "view":
    number = int(args[2])
    repo = opt("-R")
    for p in state.setdefault("prs", []):
        if p["number"] == number and p["repo"] == repo:
            print(json.dumps({"mergedAt": p.get("mergedAt"), "createdAt": p.get("createdAt")}))
            break
    else:
        sys.stderr.write("нет PR\n")
        sys.exit(1)
elif cmd == "pr" and args[1] == "create":
    repo = opt("-R")
    number = state.get("next_pr", 100)
    state["next_pr"] = number + 1
    state["prs"].append({"number": number, "repo": repo, "label": opt("--label"),
                         "state": "open", "head": opt("--head"), "title": opt("--title"),
                         "body": Path(opt("--body-file")).read_text(encoding="utf-8"),
                         "createdAt": None, "mergedAt": None})
    save()
    print(f"https://github.com/{repo}/pull/{number}")
elif cmd == "repo" and args[1] == "view":
    print(json.dumps({"url": os.environ["NP_BARE"]}))
elif cmd == "label" and args[1] == "create":
    name = args[2]
    labels = state.setdefault("labels", [])
    if "--force" not in args and name in labels:
        sys.stderr.write("label exists\n")
        sys.exit(1)
    if name not in labels:
        labels.append(name)
    save()
else:
    sys.stderr.write("неизвестная команда: " + " ".join(args) + "\n")
    sys.exit(64)
'''


FAKE_MODEL = r'''#!/usr/bin/env python3
"""Подставная модель: argv/stdin/env — в NP_MODEL_LOG, правки — по NP_MODEL_STATE."""
import json, os, sys, time
from pathlib import Path

state = json.loads(Path(os.environ["NP_MODEL_STATE"]).read_text(encoding="utf-8"))
time.sleep(state.get("sleep", 0))
prompt = sys.stdin.read()
log = {"argv": sys.argv[1:], "stdin": prompt, "env": sorted(os.environ)}
Path(os.environ["NP_MODEL_LOG"]).write_text(json.dumps(log, ensure_ascii=False), encoding="utf-8")
sys.stdout.write(state.get("stdout", ""))
for edit in state.get("edits", []):
    path = Path.cwd() / edit["file"]
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and edit.get("append"):
        path.write_text(path.read_text(encoding="utf-8") + edit["append"], encoding="utf-8")
    else:
        path.write_text(edit.get("content", ""), encoding="utf-8")
if state.get("stderr"):
    sys.stderr.write(state["stderr"])
for key in state.get("keys", []):
    print("ЗАКРЫТО: " + key)
sys.exit(state.get("rc", 0))
'''


def days_ago(n: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%SZ")


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *GIT_ID, *args],
                          check=True, capture_output=True, text=True, timeout=60)
    return proc.stdout.strip()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Песочница: bare-репозиторий для clone/push, подставные gh и модель."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "docs").mkdir()
    (seed / "docs" / "readme.md").write_text("введение проекта\n", encoding="utf-8")
    git(seed, "add", "docs/readme.md")
    git(seed, "commit", "-q", "-m", "база")
    bare = tmp_path / "bare.git"
    git(tmp_path, "clone", "--bare", "-q", str(seed), str(bare))

    state = tmp_path / "ns-state.json"
    calls = tmp_path / "ns-calls.jsonl"
    state.write_text(json.dumps({"issues": [], "prs": [], "labels": [], "search": [],
                                 "next_pr": 100}), encoding="utf-8")
    calls.write_text("", encoding="utf-8")
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    model = bin_dir / "model"
    model.write_text(FAKE_MODEL, encoding="utf-8")
    model.chmod(0o755)

    monkeypatch.setenv("NS_STATE", str(state))
    monkeypatch.setenv("NS_CALLS", str(calls))
    monkeypatch.setenv("NP_BARE", str(bare))
    monkeypatch.setenv("NP_MODEL_LOG", str(tmp_path / "model-log.json"))
    monkeypatch.setenv("NP_MODEL_STATE", str(tmp_path / "model-state.json"))
    (tmp_path / "model-state.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HW_NOTES_LOCK_DIR", str(tmp_path / "locks"))
    return SimpleNamespace(state=state, calls=calls, gh=str(gh), model=str(model),
                           tmp=tmp_path, bare=bare)


def state_of(world):
    return json.loads(world.state.read_text(encoding="utf-8"))


def save_state(world, state):
    world.state.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def calls_of(world):
    return [json.loads(line) for line in world.calls.read_text(encoding="utf-8").splitlines() if line]


def model_log(world):
    return json.loads((world.tmp / "model-log.json").read_text(encoding="utf-8"))


def set_model(world, **kw):
    (world.tmp / "model-state.json").write_text(json.dumps(kw, ensure_ascii=False),
                                                encoding="utf-8")


def seed_issue(world, number, body, repo=REPO):
    state = state_of(world)
    state["issues"].append({"number": number, "repo": repo,
                            "label": notes_debt.LABEL, "title": notes_debt.TITLE,
                            "body": body, "open": True})
    save_state(world, state)


def seed_pr(world, number, *, state="merged", label="notes-pass", body="", merged=None,
            created=None, repo=REPO):
    st = state_of(world)
    st["prs"].append({"number": number, "repo": repo, "label": label, "state": state,
                      "body": body, "mergedAt": merged, "createdAt": created})
    save_state(world, st)


def entry(file, line, text, pr):
    key = notes_debt.note_key(file, str(line), text)
    return (f"- [ ] `{file}:{line}` · {text} · PR #{pr} ({pr:07d}) <!-- nd:{key} -->\n", key)


def five_entries():
    """Пять открытых записей с PR #1..#5; даты их PR тесты досеивают при нужде."""
    lines, keys = [], []
    for i in range(1, 6):
        line, key = entry(f"f{i}.py", i, f"заметка {i}", i)
        lines.append(line)
        keys.append(key)
    return "".join(lines), keys


def run(world, *extra):
    return notes_pass.main(["--repos", REPO, "--gh-cmd", world.gh,
                            "--model-cmd", world.model, *extra])


# --- порог: 4 — пропуск, 5 — модель и PR ----------------------------------------------

def test_four_notes_skip_without_model(world, capsys):
    lines = []
    for i in range(1, 5):
        line, _ = entry(f"f{i}.py", i, f"заметка {i}", i)
        lines.append(line)
    seed_issue(world, 7, "".join(lines))
    assert run(world) == 0
    captured = capsys.readouterr()
    assert "заметок 4 < 5" in captured.out
    assert not (world.tmp / "model-log.json").exists()  # модель не вызывалась
    assert not any(a[:2] == ["pr", "create"] for a in calls_of(world))


def test_five_notes_run_model_and_open_pr(world, capsys):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    set_model(world, edits=[{"file": "docs/readme.md", "append": "правка модели\n"}],
              keys=[keys[0]])
    assert run(world) == 0
    captured = capsys.readouterr()
    assert "PR #" in captured.out
    assert model_log(world)["stdin"]  # модель получила записи на stdin
    prs = [p for p in state_of(world)["prs"] if p["label"] == notes_pass.LABEL]
    assert len(prs) == 1
    pr = prs[0]
    assert pr["state"] == "open" and pr["head"].startswith("notes-pass/")
    assert "Разбор долга заметок 20" in pr["title"]  # ГГГГ-ММ-ДД
    assert f"https://github.com/{REPO}/issues/7" in pr["body"]
    # в теле — только заявленные моделью ключи: модель закрыла keys[0]
    assert f"- nd:{keys[0]}" in pr["body"]
    for key in keys[1:]:
        assert f"- nd:{key}" not in pr["body"]
    assert "ослабление обязательной проверки — возврат" in pr["body"]
    argvs = calls_of(world)
    create = next(a for a in argvs if a[:2] == ["pr", "create"])
    assert "--draft" in create and "--label" in create and notes_pass.LABEL in create
    assert ["label", "create", notes_pass.LABEL, "-R", REPO, "--force"] in argvs
    assert state_of(world)["issues"][-1]["body"] == body  # задача долга не менялась


def test_owner_search_finds_repo(world, capsys):
    state = state_of(world)
    state["search"] = [{"repo": "REP", "number": 7, "open": True}]
    save_state(world, state)
    body, _ = five_entries()
    seed_issue(world, 7, body)
    assert notes_pass.main(["--owner", "OWN", "--gh-cmd", world.gh,
                            "--model-cmd", world.model]) == 0
    assert any(a[:3] == ["search", "issues", "--owner"] for a in calls_of(world))
    assert model_log(world)["stdin"]  # репозиторий найден поиском и обработан


# --- возраст: 61 день — закрыть, 59 — не трогать, закрытие и при трёх -----------------

def aged_setup(world):
    old61, k61 = entry("old61.py", 1, "старая 61", 1)
    old90, k90 = entry("old90.py", 2, "старая 90", 2)
    fresh59, k59 = entry("fresh59.py", 3, "свежая 59", 3)
    fresh, k4 = entry("fresh.py", 4, "свежая", 4)
    seed_issue(world, 7, old61 + old90 + fresh59 + fresh)
    seed_pr(world, 1, state="merged", label="правка", merged=days_ago(61))
    seed_pr(world, 2, state="merged", label="правка", merged=days_ago(90))
    seed_pr(world, 3, state="merged", label="правка", merged=days_ago(59))
    return [k61, k90, k59, k4]


def test_age_marks_61_and_90_not_59(world, capsys):
    aged_setup(world)
    assert run(world) == 0
    body = state_of(world)["issues"][-1]["body"]
    assert "- [x] `old61.py:1`" in body
    assert "не стоило (старше 60 дней)" in body
    assert body.count("- [x]") == 2  # 61 и 90 дней
    assert "- [ ] `fresh59.py:3`" in body  # 59 дней — не тронута
    assert "заметок 2 < 5" in capsys.readouterr().out  # осталось меньше порога
    assert not (world.tmp / "model-log.json").exists()


def test_age_closes_even_with_three_notes(world, capsys):
    lines = []
    for i in range(1, 4):
        line, _ = entry(f"o{i}.py", i, f"старая {i}", i)
        lines.append(line)
        seed_pr(world, i, state="merged", label="правка", merged=days_ago(100))
    seed_issue(world, 7, "".join(lines))
    assert run(world) == 0
    assert state_of(world)["issues"][-1]["body"].count("- [x] ") == 3
    assert "заметок 0 < 5" in capsys.readouterr().out
    assert not (world.tmp / "model-log.json").exists()


def test_unknown_date_leaves_entry_and_reports(world, capsys):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    seed_pr(world, 1, state="merged", label="правка", merged=None, created=None)
    assert run(world) == 0
    assert "- [ ] `f1.py:1`" in state_of(world)["issues"][-1]["body"]  # не тронута
    out = capsys.readouterr().out
    assert "дату не узнать" in out
    assert f"nd:{keys[0]}" in out


def test_age_uses_created_at_when_not_merged(world):
    line, _ = entry("nc.py", 1, "неслитая старая", 1)
    seed_issue(world, 7, line)
    seed_pr(world, 1, state="open", label="правка", merged=None, created=days_ago(75))
    assert run(world) == 0
    assert "не стоило" in state_of(world)["issues"][-1]["body"]


# --- прошлые разборы: открытый и слитый PR notes-pass ---------------------------------

def test_open_notes_pass_pr_blocks_model(world, capsys):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    seed_pr(world, 42, state="open", label="notes-pass", body=f"- nd:{keys[0]}\n")
    assert run(world) == 0
    captured = capsys.readouterr()
    assert "прошлый разбор открыт: #42" in captured.out
    assert not (world.tmp / "model-log.json").exists()
    assert state_of(world)["issues"][-1]["body"] == body  # галочки не ставились


def test_merged_notes_pass_pr_marks_its_keys(world, capsys):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    seed_pr(world, 12, state="merged", label="notes-pass",
            body=f"- nd:{keys[0]}\n- nd:{keys[1]}\n")
    assert run(world) == 0
    marked = state_of(world)["issues"][-1]["body"]
    for key in keys[:2]:
        line = next(l for l in marked.splitlines() if key in l)
        assert line.startswith("- [x]") and "закрыто PR #12" in line
    assert marked.count("- [x]") == 2
    assert "заметок 3 < 5" in capsys.readouterr().out  # осталось 3 — модель не нужна
    assert not (world.tmp / "model-log.json").exists()


# --- детерминированная проверка после модели ------------------------------------------

def test_model_touching_strict_path_fails_rc1(world, capsys):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    set_model(world, edits=[{"file": "src/billing/charge.py", "content": "price = 10\n"}],
              keys=[keys[0]])
    assert run(world) == 1
    captured = capsys.readouterr()
    assert "запретные пути: 1" in captured.out
    assert "src/billing/charge.py" not in captured.out
    assert not any(a[:2] == ["pr", "create"] for a in calls_of(world))


def test_model_touching_tests_folder_fails(world):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    set_model(world, edits=[{"file": "tests/test_a.py", "append": "x\n"}], keys=[keys[0]])
    assert run(world) == 1
    assert not any(a[:2] == ["pr", "create"] for a in calls_of(world))


def test_model_touching_test_basename_fails(world):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    set_model(world, edits=[{"file": "core/app_test.py", "append": "x\n"}], keys=[keys[0]])
    assert run(world) == 1
    assert not any(a[:2] == ["pr", "create"] for a in calls_of(world))


def test_model_touching_github_fails_rc1(world, capsys):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    set_model(world, edits=[{"file": ".github/workflows/ci.yml", "append": "x\n"}],
              keys=[keys[0]])
    assert run(world) == 1
    out = capsys.readouterr().out
    assert "запретные пути: 1" in out
    assert ".github" not in out
    assert not any(a[:2] == ["pr", "create"] for a in calls_of(world))


def test_model_touching_non_ascii_ci_name_fails(world, capsys):
    """Имя не в ASCII (git экранирует его кавычками без core.quotePath=false) — всё равно CI."""
    body, keys = five_entries()
    seed_issue(world, 7, body)
    set_model(world, edits=[{"file": ".github/workflows/а.yml", "append": "x\n"}],
              keys=[keys[0]])
    assert run(world) == 1
    out = capsys.readouterr().out
    assert "запретные пути: 1" in out
    assert ".github/workflows/а.yml" not in out
    assert not any(a[:2] == ["pr", "create"] for a in calls_of(world))


def test_model_no_edits_skip_rc0(world, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    assert run(world) == 0  # подставная модель по умолчанию ничего не правит
    assert "правок нет" in capsys.readouterr().out
    assert not any(a[:2] == ["pr", "create"] for a in calls_of(world))


def test_model_no_keys_no_pr(world, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    set_model(world, edits=[{"file": "docs/readme.md", "append": "x\n"}], keys=[])
    assert run(world) == 0
    assert "ЗАКРЫТО" in capsys.readouterr().out  # причина в отчёте
    assert not any(a[:2] == ["pr", "create"] for a in calls_of(world))


def test_foreign_key_not_in_pr_body(world):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    foreign = "0123456789ab"
    set_model(world, edits=[{"file": "docs/readme.md", "append": "x\n"}],
              keys=[keys[0], foreign])
    assert run(world) == 0
    pr = next(p for p in state_of(world)["prs"] if p["label"] == notes_pass.LABEL)
    assert f"- nd:{keys[0]}" in pr["body"]
    assert foreign not in pr["body"]


def test_model_failure_rc_is_failure(world, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    set_model(world, rc=3, stderr="модель сломалась")
    assert run(world) == 1
    assert "код 3" in capsys.readouterr().out
    assert not any(a[:2] == ["pr", "create"] for a in calls_of(world))


# --- телеметрия модели в отчёте -------------------------------------------------------

def last_record(world):
    return json.loads(Path(notes_pass.state_path()).read_text(encoding="utf-8"))


def first_result(world):
    return last_record(world)["results"][0]


def test_model_fields_on_no_edits_skip(world, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    answer = "посмотрел заметки\n\nправить нечего\n"
    set_model(world, stdout=answer)
    assert run(world) == 0
    assert "правок нет" in capsys.readouterr().out
    rec = first_result(world)
    assert rec["status"] == "skip"
    assert rec["model_notes"] == 5
    assert rec["model_answer_chars"] == len(answer)
    assert rec["model_answer_lines"] == 2  # пустые строки не считаются
    assert rec["model_closed_keys"] == []
    assert isinstance(rec["model_elapsed_s"], float) and rec["model_elapsed_s"] >= 0.0


def test_empty_answer_metrics(world, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    assert run(world) == 0  # подставная модель по умолчанию молчит и не правит
    assert "правок нет" in capsys.readouterr().out
    rec = first_result(world)
    assert rec["model_answer_chars"] == 0
    assert rec["model_answer_lines"] == 0
    assert rec["model_closed_keys"] == []


def test_model_error_still_records_elapsed(world, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    set_model(world, rc=3, stderr="модель сломалась")
    assert run(world) == 1
    assert "код 3" in capsys.readouterr().out
    rec = first_result(world)
    assert rec["status"] == "failed"
    assert rec["model_notes"] == 5
    assert rec["model_elapsed_s"] >= 0.0
    assert not {"model_answer_chars", "model_answer_lines",
                "model_closed_keys"} & rec.keys()  # ответа нет — метрик нет


def test_no_model_fields_when_threshold_not_met(world, capsys):
    lines = []
    for i in range(1, 5):
        line, _ = entry(f"f{i}.py", i, f"заметка {i}", i)
        lines.append(line)
    seed_issue(world, 7, "".join(lines))
    assert run(world) == 0
    assert "заметок 4 < 5" in capsys.readouterr().out
    rec = first_result(world)
    assert not {"model_notes", "model_elapsed_s", "model_answer_chars",
                "model_answer_lines", "model_closed_keys"} & rec.keys()


def test_no_model_fields_when_open_pass_pr(world, capsys):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    seed_pr(world, 42, state="open", label="notes-pass", body=f"- nd:{keys[0]}\n")
    assert run(world) == 0
    assert "прошлый разбор открыт: #42" in capsys.readouterr().out
    rec = first_result(world)
    assert not {"model_notes", "model_elapsed_s", "model_answer_chars",
                "model_answer_lines", "model_closed_keys"} & rec.keys()


def test_failed_model_output_never_reaches_json(world, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    marker = "alice:demo@example.invalid"
    set_model(world, stdout=marker, stderr=marker, rc=3)
    assert run(world, "--json") == 1
    output = capsys.readouterr().out
    assert marker not in output
    assert marker not in Path(notes_pass.state_path()).read_text()
    assert "код 3" in json.loads(output)["results"][0]["detail"]


def test_model_command_and_exception_never_reach_json(world, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    marker = "alice:demo@example.invalid"
    assert notes_pass.main(["--repos", REPO, "--gh-cmd", world.gh,
                            "--model-cmd", marker, "--json"]) == 1
    output = capsys.readouterr().out
    assert marker not in output
    assert marker not in Path(notes_pass.state_path()).read_text()
    assert "FileNotFoundError" in json.loads(output)["results"][0]["detail"]


def test_closed_keys_only_complete_selected_tokens(world, capsys):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    foreign = "0123456789ab"
    set_model(world, stdout=f"ЗАКРЫТО: {keys[0]}\nЗАКРЫТО: {keys[1]}extra\n"
                            f"ЗАКРЫТО: {foreign}abcdef\nЗАКРЫТО: {foreign}\n")
    assert run(world, "--json") == 0
    rec = json.loads(capsys.readouterr().out)["results"][0]
    assert rec["model_closed_keys"] == [keys[0]]
    assert rec["unmatched_count"] == 3
    assert foreign not in Path(notes_pass.state_path()).read_text()


def test_report_write_error_preserves_json_and_removes_tmp(world, monkeypatch, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    target = world.tmp / "alice:demo@example.invalid" / "last.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    def fail_replace(*args):
        raise PermissionError("alice:demo@example.invalid")
    monkeypatch.setattr(notes_pass.os, "replace", fail_replace)
    assert run(world, "--json") == 1  # отчёт не записан — сбой, как на main
    captured = capsys.readouterr()
    assert json.loads(captured.out)["failures"] == 0
    assert "отчёт не записан" in captured.err
    assert "alice:demo@example.invalid" not in captured.err
    assert not list(target.parent.iterdir())


@pytest.mark.parametrize("error", [notes_debt.GhError, OSError])
def test_exception_text_never_reaches_report(world, monkeypatch, capsys, error):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    marker = "alice:demo@example.invalid"
    def fail(*args, **kwargs):
        raise error(marker)
    monkeypatch.setattr(notes_pass, "repo_url", fail)
    assert run(world, "--json") == 1
    assert marker not in capsys.readouterr().out
    assert marker not in Path(notes_pass.state_path()).read_text()


def test_external_failure_messages_and_git_paths_are_not_reported(world, monkeypatch, capsys):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    marker = "alice:demo@example.invalid"
    set_model(world, edits=[{"file": f"tests/{marker}", "content": "x"}], keys=[keys[0]])
    assert run(world, "--json") == 1
    assert marker not in capsys.readouterr().out
    assert marker not in Path(notes_pass.state_path()).read_text()
    def fail(*args, **kwargs):
        raise OSError(marker)
    monkeypatch.setattr(notes_pass, "repo_url", fail)
    assert run(world, "--json") == 1
    assert marker not in capsys.readouterr().out
    assert marker not in Path(notes_pass.state_path()).read_text()


# --- ответ модели: текста в отчёте нет вовсе; права отчёта ------------------------------

def test_model_answer_text_absent_from_report(world, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    answer = ("смотрю заметки\ncurl -u alice:demo https://example.invalid\n"
              "токен token=TEST-NOTE в логах\nконец")
    set_model(world, stdout=answer)
    assert run(world, "--json") == 0
    captured = capsys.readouterr()
    report = Path(notes_pass.state_path()).read_text(encoding="utf-8")
    for leak in ("alice:demo", "TEST-NOTE", "example.invalid"):
        assert leak not in report
        assert leak not in captured.out
    rec = first_result(world)
    assert "model_answer_tail" not in rec  # поля-хвоста больше нет вовсе
    assert "смотрю заметки" not in report  # никакого текста ответа, не только секреты
    assert rec["model_answer_chars"] == len(answer)
    assert rec["model_answer_lines"] == 4
    assert rec["model_closed_keys"] == []


def test_closed_keys_sorted_unique_in_report(world, capsys):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    set_model(world, stdout=f"готово\nЗАКРЫТО: {keys[1]}\nЗАКРЫТО: {keys[0]}\n"
                            f"ЗАКРЫТО: {keys[1]}")
    assert run(world) == 0
    rec = first_result(world)
    assert rec["model_closed_keys"] == sorted({keys[0], keys[1]})


def test_report_file_is_0600_under_umask_022(world, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    old = os.umask(0o022)  # тест сам ставит umask и возвращает прежний
    try:
        assert run(world) == 0
    finally:
        os.umask(old)
    path = Path(notes_pass.state_path())
    assert (path.stat().st_mode & 0o777) == 0o600
    assert (path.parent.stat().st_mode & 0o777) == 0o700  # каталог создан с 0o700


# --- запись тела задачи: перечитывание и сверка ----------------------------------------

def test_concurrent_edit_survives_reread(world, capsys):
    old, _ = entry("old.py", 1, "старая", 1)
    body, _ = five_entries()
    seed_issue(world, 7, old + body)
    seed_pr(world, 1, state="merged", label="правка", merged=days_ago(100))
    state = state_of(world)
    state["mutate_on_issue_list"] = 2  # конкурент допишет запись до нашей записи
    save_state(world, state)
    assert run(world) == 0
    final = state_of(world)["issues"][-1]["body"]
    assert "чужая запись конкурента" in final  # чужая правка не потеряна
    assert "- [x] `old.py:1`" in final
    assert "не стоило (старше 60 дней)" in final


def test_lost_writes_are_rc1(world, capsys):
    old, _ = entry("old.py", 1, "старая", 1)
    seed_issue(world, 7, old)
    seed_pr(world, 1, state="merged", label="правка", merged=days_ago(100))
    state = state_of(world)
    state["lose_edits"] = 99
    save_state(world, state)
    assert run(world) == 1
    captured = capsys.readouterr()
    assert "не сошлось" in captured.out
    assert "- [ ] `old.py:1`" in state_of(world)["issues"][-1]["body"]  # тело не тронуто


def test_gh_failure_is_per_repo_failure(world, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    state = state_of(world)
    state["fail"] = True
    save_state(world, state)
    assert run(world) == 1
    assert "gh" in capsys.readouterr().out


# --- модель по умолчанию ----------------------------------------------------------------

def test_default_model_argv_has_no_bypass_or_write(world, monkeypatch):
    """Умолчальный argv через настоящий путь запуска: claude находится по PATH."""
    body, keys = five_entries()
    seed_issue(world, 7, body)
    claude = world.tmp / "bin" / "claude"
    claude.write_text(FAKE_MODEL, encoding="utf-8")
    claude.chmod(0o755)
    (world.tmp / "model-state.json").write_text(
        json.dumps({"edits": [{"file": "docs/readme.md", "append": "x\n"}],
                    "keys": [keys[0]]}), encoding="utf-8")
    monkeypatch.setenv("PATH", str(world.tmp / "bin") + ":" +
                       __import__("os").environ.get("PATH", ""))
    assert notes_pass.main(["--repos", REPO, "--gh-cmd", world.gh]) == 0
    log = model_log(world)
    joined = " ".join(log["argv"])
    assert "--dangerously-skip-permissions" not in joined
    assert "bypass" not in joined.lower()
    assert "Bash" not in joined and "Write" not in joined
    assert "--model" in log["argv"] and "haiku" in log["argv"]
    assert "--strict-mcp-config" in log["argv"]
    assert "ALLOW_HEADLESS_AGENT" not in log["env"]
    assert keys[0] in log["stdin"]  # записи с ключами в промпте
    assert "не ослаблять" in log["stdin"]


# --- сухой прогон и отчёт ---------------------------------------------------------------

def test_dry_run_writes_nothing_and_runs_no_model(world, capsys):
    old, _ = entry("old.py", 1, "старая", 1)
    body, _ = five_entries()
    seed_issue(world, 7, old + body)
    seed_pr(world, 1, state="merged", label="правка", merged=days_ago(100))
    assert run(world, "--dry-run") == 0
    captured = capsys.readouterr()
    assert "сухой прогон" in captured.out
    assert not any(a[:2] == ["issue", "edit"] for a in calls_of(world))
    assert not any(a[:2] == ["pr", "create"] for a in calls_of(world))
    assert not (world.tmp / "model-log.json").exists()
    record = json.loads(Path(notes_pass.state_path()).read_text(encoding="utf-8"))
    assert record["dry_run"] is True and record["results"][0]["status"] == "skip"


def test_report_written_and_json_output(world, capsys):
    body, keys = five_entries()
    seed_issue(world, 7, body)
    set_model(world, edits=[{"file": "docs/readme.md", "append": "x\n"}], keys=[keys[0]])
    assert run(world, "--json") == 0
    record = json.loads(capsys.readouterr().out)
    assert record["failures"] == 0
    assert record["results"][0]["status"] == "pr"
    assert record["results"][0]["pr"] >= 100
    on_disk = json.loads(Path(notes_pass.state_path()).read_text(encoding="utf-8"))
    assert on_disk["results"] == record["results"]


def test_any_repo_failure_is_rc1(world, capsys):
    short = "".join(entry(f"g{i}.py", i, f"заметка {i}", i)[0] for i in range(1, 4))
    body, keys = five_entries()
    seed_issue(world, 7, short, repo="OWN/GOOD")
    seed_issue(world, 7, body, repo="OWN/BAD")
    set_model(world, edits=[{"file": "tests/test_x.py", "append": "x\n"}], keys=[keys[0]])
    assert notes_pass.main(["--repos", "OWN/GOOD,OWN/BAD", "--gh-cmd", world.gh,
                            "--model-cmd", world.model]) == 1
    out = capsys.readouterr().out
    assert "[OWN/GOOD]" in out and "[OWN/BAD]" in out
    assert "сбоев 1" in out


# --- реестр и подкоманда hw-run ----------------------------------------------------------

def test_registry_accepts_notes_pass():
    registry = Path(__file__).resolve().parents[3] / "config" / "regular-duties.yaml"
    duties = {d["name"]: d for d in hw_duties.load_registry(registry)["duties"]}
    duty = duties["notes-pass"]
    assert duty["every_s"] == 604800
    assert duty["timeout_s"] == 3600.0
    assert duty["prod"] is False
    assert duty["expect_rc"] == 0
    assert duty["command"][:4] == ["python3", "tools/hw-run/hw_run.py", "notes-pass", "--owner"]
    assert duty["command"][4] == "Vostos007"


def test_hw_run_subcommand_smoke(world, capsys):
    import hw_run
    body, keys = five_entries()
    seed_issue(world, 7, body)
    set_model(world, edits=[{"file": "docs/readme.md", "append": "x\n"}], keys=[keys[0]])
    rc = hw_run.main(["notes-pass", "--repos", REPO, "--gh-cmd", world.gh,
                      "--model-cmd", world.model, "--json"])
    assert rc == 0
    record = json.loads(capsys.readouterr().out)
    assert record["results"][0]["status"] == "pr"


def test_hw_run_subcommand_failure_is_rc1(world):
    import hw_run
    body, _ = five_entries()
    seed_issue(world, 7, body)
    set_model(world, rc=9, stderr="нет")
    assert hw_run.main(["notes-pass", "--repos", REPO, "--gh-cmd", world.gh,
                        "--model-cmd", world.model]) == 1


def test_owner_and_repos_are_exclusive():
    assert notes_pass.main(["--owner", "A", "--repos", "A/B"]) == 2


def test_missing_both_owner_and_repos():
    assert notes_pass.main([]) == 2


# --- недоверенные входы и вывод ----------------------------------------------------------

def test_invalid_repo_is_counted_without_echo(world, monkeypatch, capsys):
    marker = "alice:demo@example.invalid"
    target = world.tmp / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    assert notes_pass.main(["--repos", f"{REPO},{marker}/repo", "--gh-cmd", world.gh,
                            "--json"]) == 0
    captured = capsys.readouterr()
    record = json.loads(captured.out)
    assert record["invalid_repo_count"] == 1
    assert record["repos"] == [REPO]
    assert marker not in captured.out + captured.err + target.read_text()


def test_invalid_search_repo_is_counted_without_echo(world, monkeypatch, capsys):
    marker = "alice:demo@example.invalid"
    target = world.tmp / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    state = state_of(world)
    state["search"] = [{"number": 1, "repo": marker}, {"number": 2, "repo": "REP"}]
    save_state(world, state)
    assert notes_pass.main(["--owner", "OWN", "--gh-cmd", world.gh, "--json"]) == 0
    captured = capsys.readouterr()
    record = json.loads(captured.out)
    assert record["invalid_repo_count"] == 1
    assert record["repos"] == [REPO]
    assert marker not in captured.out + captured.err + target.read_text()


def test_bad_repos_error_has_no_argument(world, capsys):
    marker = "alice:demo@example.invalid"
    assert notes_pass.main(["--repos", marker]) == 2
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err
    assert "--repos: ожидается OWNER/NAME" in captured.err


def test_report_and_clone_paths_are_not_printed(world, monkeypatch, capsys):
    marker = "alice:demo@example.invalid"
    target = world.tmp / marker / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    body, _ = five_entries()
    seed_issue(world, 7, body)
    monkeypatch.setattr(notes_pass, "cache_root", lambda: world.tmp / marker / "cache")
    def fail_remove(*args):
        raise PermissionError(marker)
    monkeypatch.setattr(notes_pass.shutil, "rmtree", fail_remove)
    assert run(world) == 0
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err + target.read_text()
    assert "клон не удалён: PermissionError" in captured.err
    assert "отчёт записан" in captured.out


def test_bad_pr_fields_are_skipped_and_counted(world, monkeypatch, capsys):
    marker = "alice:demo@example.invalid"
    target = world.tmp / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    body, _ = five_entries()
    seed_issue(world, 7, body)
    seed_pr(world, marker, body="malformed")
    assert run(world, "--json") == 0
    captured = capsys.readouterr()
    record = json.loads(captured.out)
    assert record["invalid_record_count"] == 1
    assert marker not in captured.out + captured.err + target.read_text()


def test_search_bad_number_is_skipped(world, monkeypatch, capsys):
    marker = "alice:demo@example.invalid"
    target = world.tmp / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    original = notes_debt.gh_run
    def gh(args, cmd):
        if args[:2] == ["search", "issues"]:
            return json.dumps([{"number": marker, "repository": {"nameWithOwner": REPO}}])
        return original(args, cmd)
    monkeypatch.setattr(notes_debt, "gh_run", gh)
    assert notes_pass.main(["--owner", "OWN", "--gh-cmd", world.gh, "--json"]) == 0
    captured = capsys.readouterr()
    record = json.loads(captured.out)
    assert record["invalid_record_count"] == 1
    assert record["repos"] == []
    assert marker not in captured.out + captured.err + target.read_text()


def test_bad_issue_fields_are_skipped_and_counted(world, monkeypatch, capsys):
    marker = "alice:demo@example.invalid"
    target = world.tmp / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    seed_issue(world, marker, "bad")
    seed_issue(world, 7, "")
    assert run(world, "--json") == 0
    captured = capsys.readouterr()
    record = json.loads(captured.out)
    assert record["invalid_record_count"] == 1
    assert marker not in captured.out + captured.err + target.read_text()


@pytest.mark.parametrize("command, message", [("'alice:demo@example.invalid", "не разбирается"),
                                               ("  ", "пусто")])
def test_bad_model_command_is_rejected_without_echo(world, capsys, command, message):
    assert notes_pass.main(["--repos", REPO, "--model-cmd", command]) == 2
    captured = capsys.readouterr()
    assert message in captured.err
    assert "alice:demo@example.invalid" not in captured.out + captured.err


def test_overlarge_age_does_not_crash(world, capsys):
    marker = "alice:demo@example.invalid"
    body, _ = five_entries()
    seed_issue(world, 7, body)
    assert notes_pass.main(["--repos", REPO, "--gh-cmd", world.gh,
                            "--max-age-days", "9999999999"]) == 2
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err


def test_invalid_cli_and_gh_command_do_not_echo(world, monkeypatch, capsys):
    marker = "alice:demo@example.invalid"
    target = world.tmp / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    assert notes_pass.main(["--repos", REPO, "--min-notes", marker]) == 2
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err
    assert notes_pass.main(["--repos", REPO, "--gh-cmd", marker + "\0", "--json"]) == 1
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err + target.read_text()


def test_garbage_inputs_are_not_echoed_and_report_is_written(world, monkeypatch, capsys):
    marker = "alice:demo@example.invalid"
    target = world.tmp / marker / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    monkeypatch.setattr(notes_pass, "cache_root", lambda: world.tmp / marker / "cache")
    body, _ = five_entries()
    seed_issue(world, 7, body)
    seed_pr(world, marker, body=marker)
    real_git = notes_pass.git_run
    def fake_git(argv, cwd=None):
        if "diff" in argv:
            return f"tests/{marker}\0.\0"
        return real_git(argv, cwd)
    monkeypatch.setattr(notes_pass, "git_run", fake_git)
    set_model(world, stdout=marker, stderr=marker)
    assert notes_pass.main(["--repos", f"{REPO}, {marker}/repo", "--gh-cmd", world.gh,
                            "--model-cmd", world.model, "--json"]) == 1
    captured = capsys.readouterr()
    report = target.read_text()
    assert json.loads(report)["invalid_repo_count"] == 1
    assert json.loads(report)["invalid_record_count"] == 1
    assert marker not in captured.out + captured.err + report


# --- находки ревью: пробел в --repos, «.», «..», usage-ошибки, мусор от gh --------------

def test_repos_with_space_after_comma_are_processed(world, monkeypatch, capsys):
    """Пробел после запятой не отбрасывает репозиторий (регрессия)."""
    target = world.tmp / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    body, _ = five_entries()
    seed_issue(world, 7, body, repo="OWN/GOOD")
    seed_issue(world, 7, body, repo="OWN/OTHER")
    for repo in ("OWN/GOOD", "OWN/OTHER"):
        for i in range(1, 6):
            seed_pr(world, i, state="merged", label="правка", merged=days_ago(1), repo=repo)
    assert notes_pass.main(["--repos", "OWN/GOOD, OWN/OTHER", "--gh-cmd", world.gh,
                            "--model-cmd", world.model, "--json"]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["invalid_repo_count"] == 0
    assert record["repos"] == ["OWN/GOOD", "OWN/OTHER"]
    assert [r["repo"] for r in record["results"]] == ["OWN/GOOD", "OWN/OTHER"]


def test_dot_and_dotdot_segments_are_invalid(world, monkeypatch, capsys):
    """Сегменты «.» и «..» у OWNER или NAME не проходят проверку имени."""
    target = world.tmp / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    assert notes_pass.main(["--repos", "../demo,demo/..", "--gh-cmd", world.gh,
                            "--model-cmd", world.model, "--json"]) == 0
    captured = capsys.readouterr()
    record = json.loads(captured.out)
    assert record["invalid_repo_count"] == 2
    assert record["repos"] == []
    assert record["results"] == []


@pytest.mark.parametrize("argv", [
    ["--repos", REPO, "--model-cmd", "'alice:demo@example.invalid", "--json"],
    ["--repos", REPO, "--min-notes", "abc", "--json"],
])
def test_usage_error_prints_json_and_skips_report(world, monkeypatch, capsys, argv):
    """Ошибка использования (argparse, --model-cmd): rc 2, JSON в stdout,
    отчёт last.json не пишется — прогона не было."""
    target = world.tmp / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    marker = "alice:demo@example.invalid"
    assert notes_pass.main(argv) == 2
    captured = capsys.readouterr()
    record = json.loads(captured.out)
    assert record["status"] == "usage_error"
    assert isinstance(record["detail"], str) and marker not in record["detail"]
    assert marker not in captured.out + captured.err
    assert not target.exists()


def test_deep_json_in_issue_list_is_repo_failure(world, monkeypatch, capsys):
    """Глубокая вложенность в ответе gh (RecursionError) — сбой репозитория,
    не падение всего прогона; отчёт пишется."""
    target = world.tmp / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    body, _ = five_entries()
    seed_issue(world, 7, body)
    deep = "[" * 20000 + "]" * 20000
    original = notes_debt.gh_run
    def gh(args, cmd):
        return deep if args[:2] == ["issue", "list"] else original(args, cmd)
    monkeypatch.setattr(notes_debt, "gh_run", gh)
    assert run(world, "--json") == 1
    captured = capsys.readouterr()
    record = json.loads(captured.out)
    assert record["results"][0]["status"] == "failed"
    assert "gh" in record["results"][0]["detail"]
    assert json.loads(target.read_text())["failures"] == 1
    assert deep not in captured.out + captured.err + target.read_text()


def test_deep_json_in_pr_view_leaves_dates_unknown(world, monkeypatch, capsys):
    """Глубокая вложенность в gh pr view — дата не узнаётся, запись не тронута,
    прогон продолжается."""
    body, _ = five_entries()
    seed_issue(world, 7, body)
    deep = "[" * 20000 + "]" * 20000
    original = notes_debt.gh_run
    def gh(args, cmd):
        return deep if args[:2] == ["pr", "view"] else original(args, cmd)
    monkeypatch.setattr(notes_debt, "gh_run", gh)
    assert run(world, "--json") == 0
    captured = capsys.readouterr()
    record = json.loads(captured.out)
    assert record["results"][0]["status"] == "skip"
    assert record["results"][0]["unknown_dates"]
    assert "дату не узнать" in captured.out


@pytest.mark.parametrize("bad_path", [".", ".."])
def test_dot_path_from_diff_is_forbidden(world, monkeypatch, capsys, bad_path):
    """Путь без частей или «.»/«..» от git diff — запрещённый путь, без IndexError."""
    target = world.tmp / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    body, _ = five_entries()
    seed_issue(world, 7, body)
    real_git = notes_pass.git_run
    def fake_git(argv, cwd=None):
        if "diff" in argv:
            return f"docs/readme.md\0{bad_path}\0"
        return real_git(argv, cwd)
    monkeypatch.setattr(notes_pass, "git_run", fake_git)
    assert run(world, "--json") == 1
    captured = capsys.readouterr()
    record = json.loads(captured.out)
    assert record["results"][0]["status"] == "failed"
    assert "запретные пути: 1" in record["results"][0]["detail"]
    assert json.loads(target.read_text())["failures"] == 1


def test_state_path_error_is_report_write_failure(world, monkeypatch, capsys):
    """Неопределимый путь отчёта (RuntimeError от state_path) — как сбой записи:
    предупреждение в stderr без значений, rc 1, --json печатается."""
    marker = "alice:demo@example.invalid"
    def boom():
        raise RuntimeError(marker)
    monkeypatch.setattr(notes_pass, "state_path", boom)
    body, _ = five_entries()
    seed_issue(world, 7, body)
    assert run(world, "--json") == 1
    captured = capsys.readouterr()
    record = json.loads(captured.out)
    assert record["failures"] == 0
    assert "отчёт не записан: RuntimeError" in captured.err
    assert marker not in captured.out + captured.err


def test_unexpected_exception_is_repo_failure(world, monkeypatch, capsys):
    """Непредвиденное исключение внутри прогона репозитория — статус failed
    с типом в detail, отчёт пишется."""
    marker = "alice:demo@example.invalid"
    target = world.tmp / "report.json"
    monkeypatch.setattr(notes_pass, "state_path", lambda: str(target))
    def boom(body):
        raise KeyError(marker)
    monkeypatch.setattr(notes_pass, "open_entries", boom)
    seed_issue(world, 7, "текст без записей")
    assert run(world, "--json") == 1
    captured = capsys.readouterr()
    record = json.loads(captured.out)
    assert record["results"][0]["status"] == "failed"
    assert record["results"][0]["detail"] == "сбой: KeyError"
    assert marker not in captured.out + captured.err + target.read_text()


# --- модель зависла: таймаут — сбой ------------------------------------------------------

def test_model_timeout_is_failure(world, monkeypatch, capsys):
    body, _ = five_entries()
    seed_issue(world, 7, body)
    monkeypatch.setattr(notes_pass, "MODEL_TIMEOUT_S", 0.05)
    set_model(world, sleep=0.5)
    assert run(world) == 1
    assert "не уложилась" in capsys.readouterr().out


def test_save_report_ignores_stale_tmp_from_aborted_run(tmp_path):
    # Оборванный прошлый прогон оставил tmp — новый отчёт всё равно пишется, 0o600.
    target = tmp_path / "state" / "last.json"
    target.parent.mkdir()
    (target.parent / "last.json.tmp").write_text("stale")
    notes_pass.save_report(str(target), {"a": 1})
    assert json.loads(target.read_text()) == {"a": 1}
    assert target.stat().st_mode & 0o777 == 0o600
    assert not [p for p in target.parent.iterdir() if p.name.startswith("last.json.") and p.name != "last.json.tmp"]


# --- круг 6 (находки Codex на 00000000) ---------------------------------------------------

MARKER6 = "alice:demo@example.invalid"


def test_closed_claim_only_at_line_start():
    """«НЕ ЗАКРЫТО: KEY» и упоминание внутри фразы — не подтверждение закрытия."""
    answer = ("НЕ ЗАКРЫТО: abcdef012345 — требуется ручная проверка\n"
              "ЗАКРЫТО: 0123456789ab\n"
              "  - ЗАКРЫТО: 111111111111\n"
              "текст ЗАКРЫТО: 222222222222\n")
    assert notes_pass.CLOSED_RE.findall(answer) == ["0123456789ab", "111111111111"]


def _hw_run_notes(*args, env_extra=None):
    script = Path(notes_pass.__file__).resolve().parent / "hw_run.py"
    env = {**os.environ, **(env_extra or {})}
    return subprocess.run([sys.executable, "-B", str(script), "notes-pass", *args],
                          capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                          env=env)


def test_hw_run_notes_pass_bad_int_is_usage_error_without_echo():
    proc = _hw_run_notes("--repos", "alice/demo", "--json", "--min-notes", MARKER6,
                         "--gh-cmd", "/bin/false", "--model-cmd", "/bin/false")
    assert proc.returncode == 2
    assert json.loads(proc.stdout) == {"status": "usage_error", "detail": "аргументы не разбираются"}
    assert MARKER6 not in proc.stdout + proc.stderr


def test_hw_run_notes_pass_bad_model_cmd_same_contract():
    proc = _hw_run_notes("--repos", "alice/demo", "--json", "--gh-cmd", "/bin/false",
                         "--model-cmd", "'" + MARKER6)
    assert proc.returncode == 2
    assert json.loads(proc.stdout) == {"status": "usage_error", "detail": "--model-cmd: не разбирается"}
    assert MARKER6 not in proc.stdout + proc.stderr


def test_hw_run_notes_pass_unwritable_state_exits_nonzero(tmp_path):
    """Ревью r6: каталог состояния недоступен — отчёт не записан, код 1 (не 0), JSON есть."""
    blocker = tmp_path / "state-file"
    blocker.write_text("x")
    proc = _hw_run_notes("--repos", ",", "--dry-run", "--json",
                         env_extra={"XDG_STATE_HOME": str(blocker)})
    assert proc.returncode == 1
    assert "отчёт не записан" in proc.stderr
    assert json.loads(proc.stdout)["failures"] == 0
