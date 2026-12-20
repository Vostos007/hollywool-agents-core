"""Замер ревью раз в две недели (review_measure, TruthSource #191).

Только внешнее поведение: учебный архив заданий в tmp_path на входе — метрики,
код выхода, тревога и файлы состояния на выходе. gh — подставной скрипт, сеть
не вызывается; настоящий архив и настоящее состояние hw-run не читаются и не
пишутся (пути передаются явно). Реестр проверяется на настоящем файле
config/regular-duties.yaml (только чтение).
"""

import json
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_duties  # noqa: E402
import review_measure  # noqa: E402

SINCE, UNTIL = "2026-11-15", "2026-11-25"
ACCEPT = "ВЕРДИКТ: ПРИНЯТО\nSHA: " + "a" * 40
NOTES = "ВЕРДИКТ: ПРИНЯТО с заметками\nSHA: " + "b" * 40 + "\n\n- `a.py:1` · **note** · мелочь"
RETURN_PLAIN = "ВЕРДИКТ: ВОЗВРАТ\nSHA: " + "c" * 40 + "\n\n- `a.py:2` · **note** · мелочь"
RETURN_BLOCK = "ВЕРДИКТ: ВОЗВРАТ\nSHA: " + "d" * 40 + "\n\n- `src/x.py:10` · **blocking** · сломано"
NO_VERDICT = "Просто слова, вердикта нет."
TWO_PRS = json.dumps([
    {"number": 1, "title": "fix(engine): падение расчёта", "mergedAt": "2026-11-18T10:00:00Z"},
    {"number": 2, "title": 'Revert "feat(engine): попытка"', "mergedAt": "2026-11-19T10:00:00Z"},
    {"number": 3, "title": "feat(engine): обычное изменение", "mergedAt": "2026-11-19T11:00:00Z"},
], ensure_ascii=False)
ONE_FIX_PR = json.dumps([
    {"number": 5, "title": "fix: мелочь", "mergedAt": "2026-11-18T10:00:00Z"},
], ensure_ascii=False)


def write_job(state: Path, folder: str, name: str, created: str,
              root: str | None, answer: str | None) -> None:
    """Задание учебного архива: json + журнал с меткой Final output (как у codex)."""
    jobs = state / folder / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    obj = {"createdAt": created, "kind": "task"}
    if root is not None:
        obj["workspaceRoot"] = root
    (jobs / f"task-{name}.json").write_text(json.dumps(obj), encoding="utf-8")
    if answer is not None:
        log = "[2026-11-20T09:00:00.000Z] начало\n[2026-11-20T09:01:00.000Z] Final output\n" + answer
        (jobs / f"task-{name}.log").write_text(log, encoding="utf-8")


@pytest.fixture
def archive(tmp_path) -> Path:
    """Известные цифры: 10 вердиктов, 7 возвратов (3 блокирующих), 2 копии с 3+,
    1 без вердикта, 1 нечитаемый журнал, 2 задания вне окна."""
    state = tmp_path / "archive"
    write_job(state, "alpha-1111111111111111", "t-a1", "2026-11-20T10:00:00Z", "/w/A", RETURN_BLOCK)
    write_job(state, "alpha-1111111111111111", "t-a2", "2026-11-20T11:00:00Z", "/w/A", RETURN_PLAIN)
    write_job(state, "alpha-1111111111111111", "t-a3", "2026-11-20T12:00:00Z", "/w/A", RETURN_BLOCK)
    write_job(state, "alpha-1111111111111111", "t-a4", "2026-11-20T13:00:00Z", "/w/A", ACCEPT)
    write_job(state, "beta-2222222222222222", "t-b1", "2026-11-21T10:00:00Z", "/w/B", RETURN_BLOCK)
    write_job(state, "beta-2222222222222222", "t-b2", "2026-11-21T11:00:00Z", "/w/B", RETURN_PLAIN)
    write_job(state, "beta-2222222222222222", "t-b3", "2026-11-21T12:00:00Z", "/w/B", RETURN_PLAIN)
    write_job(state, "gamma-3333333333333333", "t-c1", "2026-11-22T10:00:00Z", "/w/C", RETURN_PLAIN)
    write_job(state, "gamma-3333333333333333", "t-c2", "2026-11-22T11:00:00Z", "/w/C", ACCEPT)
    write_job(state, "gamma-3333333333333333", "t-c3", "2026-11-22T12:00:00Z", "/w/C", NOTES)
    write_job(state, "delta-4444444444444444", "t-d1", "2026-11-23T10:00:00Z", "/w/D", NO_VERDICT)
    write_job(state, "epsilon-555555555555555", "t-e1", "2026-11-10T10:00:00Z", "/w/E", RETURN_PLAIN)
    write_job(state, "epsilon-555555555555555", "t-e2", "2026-11-30T10:00:00Z", "/w/E", ACCEPT)
    write_job(state, "zeta-6666666666666666", "t-f1", "2026-11-23T11:00:00Z", "/w/F", None)
    return state


def make_gh(tmp_path: Path, payload: str, calls: Path) -> str:
    """Подставной gh: свои аргументы дописывает в файл calls, печатает payload."""
    script = tmp_path / "fake-gh.sh"
    body = ("#!/bin/sh\n"
            f"printf '%s\\n' \"$@\" >> {shlex.quote(str(calls))}\n"
            "cat <<'PRJSON'\n" + payload + "\nPRJSON\n")
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def run(out: Path, archive: Path, extra=(), gh="false") -> int:
    """gh по умолчанию заведомо неуспешный: никакой тест не ходит в сеть даже за чтением."""
    args = ["--state-dir", str(archive), "--out-dir", str(out), "--since", SINCE, "--until", UNTIL,
            "--gh", str(gh)]
    return review_measure.main([*args, *extra])


def test_known_numbers(tmp_path, archive, capsys):
    out, calls = tmp_path / "out", tmp_path / "gh-calls"
    gh = make_gh(tmp_path, TWO_PRS, calls)
    rc = run(out, archive, extra=["--json"], gh=gh)
    assert rc == 0
    record = json.loads(capsys.readouterr().out)
    assert record["window"] == {"since": SINCE, "until": UNTIL}
    assert record["jobs"] == 14
    assert record["jobs_in_window"] == 12
    assert record["verdicts"] == 10
    assert record["returns"] == 7
    assert record["return_share"] == 0.7
    assert record["blocking_returns"] == 3
    assert record["blocking_share_of_returns"] == round(3 / 7, 4)
    assert record["copies_with_returns"] == 3
    assert record["copies_3plus"] == 2
    assert record["median_returns_per_copy"] == 3
    assert record["max_returns_per_copy"] == 3
    assert record["no_verdict"] == 1
    assert record["broken"] == 1
    assert record["post_merge_breaks"] == 2
    assert record["post_merge_breaks_previous"] is None
    assert record["alert"] is None
    assert record["goal_met"] is False
    assert record["baseline"]["verdicts"] == 317
    # контракт вызова gh: слитые PR с начала окна, лимит 200
    seen = calls.read_text(encoding="utf-8").splitlines()
    assert f"merged:>={SINCE}" in seen
    assert seen[seen.index("-R") + 1] == "Vostos007/hollywool-agents"
    assert seen[seen.index("--limit") + 1] == "200"
    # состояние записано и совпадает с выводом
    assert json.loads((out / "last.json").read_text(encoding="utf-8")) == record
    history = (out / "history.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(history) == 1
    assert json.loads(history[0]) == record


def test_text_output(tmp_path, archive, capsys):
    rc = run(tmp_path / "out", archive, gh="false")  # gh заведомо не отвечает, сети нет
    assert rc == 0
    text = capsys.readouterr().out
    assert "вердиктов 10" in text
    assert "возвратов 7 (70%)" in text
    assert "медиана 3" in text
    assert "нет данных" in text  # gh не вызван — метрика не ноль, а «нет данных»


def test_gh_failure_gives_null(tmp_path, archive):
    out = tmp_path / "out"
    rc = run(out, archive, gh="false")
    assert rc == 0
    record = json.loads((out / "last.json").read_text(encoding="utf-8"))
    assert record["post_merge_breaks"] is None
    assert record["verdicts"] == 10  # остальные метрики считаются


def test_alert_on_growth(tmp_path, archive):
    out = tmp_path / "out"
    out.mkdir()
    (out / "last.json").write_text(json.dumps({"post_merge_breaks": 1}), encoding="utf-8")
    gh = make_gh(tmp_path, TWO_PRS, tmp_path / "gh-calls")
    rc = run(out, archive, gh=gh)
    assert rc == 0  # тревога не меняет код выхода
    record = json.loads((out / "last.json").read_text(encoding="utf-8"))
    assert record["post_merge_breaks_previous"] == 1
    assert record["alert"] is not None
    assert "50%" in record["alert"]


def test_no_alert_without_growth(tmp_path, archive):
    out = tmp_path / "out"
    out.mkdir()
    (out / "last.json").write_text(json.dumps({"post_merge_breaks": 1}), encoding="utf-8")
    gh = make_gh(tmp_path, ONE_FIX_PR, tmp_path / "gh-calls")
    rc = run(out, archive, gh=gh)
    assert rc == 0
    record = json.loads((out / "last.json").read_text(encoding="utf-8"))
    assert record["post_merge_breaks"] == 1
    assert record["alert"] is None


def test_missing_archive_rc2(tmp_path, capsys):
    out = tmp_path / "out"
    assert run(out, tmp_path / "no-such-archive") == 2
    empty = tmp_path / "empty-archive"
    empty.mkdir()
    assert run(out, empty) == 2
    assert "архив не читается" in capsys.readouterr().err
    assert not (out / "last.json").exists()  # без замера состояние не пишется


def test_history_trimmed_to_200(tmp_path, archive):
    out = tmp_path / "out"
    out.mkdir()
    filler = "\n".join(json.dumps({"n": i}) for i in range(250))
    (out / "history.jsonl").write_text(filler + "\n", encoding="utf-8")
    assert run(out, archive) == 0
    history = (out / "history.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(history) == 200
    assert json.loads(history[-1])["verdicts"] == 10  # новая запись сохранилась


def test_state_write_failure_rc1(tmp_path, archive, capsys):
    blocker = tmp_path / "blocker"
    blocker.write_text("не каталог", encoding="utf-8")
    assert run(blocker, tmp_path / "archive") == 1
    assert "состояние не записано" in capsys.readouterr().err


def test_window_boundaries_and_copy_fallback(tmp_path):
    state = tmp_path / "archive"
    write_job(state, "gamma-3333333333333333", "t1", "2026-11-15T00:00:00Z", None, RETURN_PLAIN)
    write_job(state, "gamma-3333333333333333", "t2", "2026-11-24T23:59:59Z", "/w/X", RETURN_PLAIN)
    write_job(state, "gamma-3333333333333333", "t3", "2026-11-25T00:00:00Z", "/w/X", RETURN_PLAIN)
    since = datetime(2026, 11, 15, tzinfo=timezone.utc)
    until = datetime(2026, 11, 25, tzinfo=timezone.utc)
    got = review_measure.measure(state, since, until)
    assert got["verdicts"] == 2  # полночь конца окна не входит
    assert got["per_copy"] == {"gamma": 1, "/w/X": 1}  # без workspaceRoot — имя папки без хеша


def test_registry_has_review_measure():
    registry = Path(__file__).resolve().parents[3] / "config" / "regular-duties.yaml"
    duties = {d["name"]: d for d in hw_duties.load_registry(registry)["duties"]}
    duty = duties["review-measure"]
    assert duty["every_s"] == 14 * 86400
    assert duty["expect_rc"] == 0
    assert duty["prod"] is False
    assert duty["consumer"] is None  # накопитель ограничивает сам скрипт
    assert duty["limit"] is None
    assert duty["command"][-2:] == ["tools/hw-run/review_measure.py", "--json"]


# --- круг 2: находка Codex (mergedAt вне окна) и прежний английский якорь -------------

def test_pr_merged_after_window_is_not_counted(tmp_path, archive):
    """Поиск gh знает только нижнюю границу: PR, слитый в полночь после окна, не считается
    (находка Codex — ложная тревога при прошлом 0)."""
    out = tmp_path / "out"
    out.mkdir()
    (out / "last.json").write_text(json.dumps({"post_merge_breaks": 0}), encoding="utf-8")
    late = json.dumps([
        {"number": 7, "title": "fix: после окна", "mergedAt": "2026-11-26T00:00:00Z"},
        {"number": 8, "title": "fix: до окна", "mergedAt": "2026-11-14T23:59:59Z"},
    ], ensure_ascii=False)
    gh = make_gh(tmp_path, late, tmp_path / "gh-calls")
    assert run(out, archive, gh=gh) == 0
    record = json.loads((out / "last.json").read_text(encoding="utf-8"))
    assert record["post_merge_breaks"] == 0
    assert record["alert"] is None


@pytest.mark.parametrize("anchor, counted_as_return", [
    ("Вердикт: REJECT", True), ("Вердикт: CHANGES", True), ("**Вердикт:** RETURN", True),
    ("Вердикт: ACCEPT", False),
])
def test_legacy_english_anchor_is_a_verdict(tmp_path, anchor, counted_as_return):
    """Ответы Codex до 27.11 кончались «Вердикт: REJECT|CHANGES|ACCEPT»: для замера это
    вердикт (иначе почти весь архив уходит в «без вердикта», база 74% не воспроизводится)."""
    state = tmp_path / "archive"
    write_job(state, "old-7777777777777777", "t-o1", "2026-11-20T10:00:00Z", "/w/O",
              "Находки по коду.\n\nТесты не запускались.\n\n" + anchor + "\n")
    out = tmp_path / "out"
    assert run(out, state) == 0
    record = json.loads((out / "last.json").read_text(encoding="utf-8"))
    assert record["verdicts"] == 1
    assert record["returns"] == (1 if counted_as_return else 0)
    assert record["no_verdict"] == 0


@pytest.mark.parametrize("prefix_anchor", [
    "Вердикт: RETURNED",
    "Вердикт: ACCEPTANCE",
    "**Вердикт:** ACCEPTABLE",
    "Вердикт: REJECTED",
    "Вердикт: CHANGES_ONLY",
])
def test_legacy_anchor_does_not_match_by_prefix(tmp_path, prefix_anchor):
    """#639: слово, которое только начинается с RETURN/ACCEPT/REJECT/CHANGES,
    не принимается за вердикт прежнего якоря."""
    state = tmp_path / "archive"
    write_job(state, "old-8888888888888888", "t-o2", "2026-11-20T10:00:00Z", "/w/O",
              "Находки по коду.\n\n" + prefix_anchor + "\n")
    out = tmp_path / "out"
    assert run(out, state) == 0
    record = json.loads((out / "last.json").read_text(encoding="utf-8"))
    assert record["verdicts"] == 0
    assert record["returns"] == 0
    assert record["no_verdict"] == 1
