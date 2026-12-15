"""obsarchive: внешнее поведение CLI scan/apply/restore на учебном журнале.

Тесты зовут код так, как зовёт пользователь (дело реестра или человек):
subprocess к obsarchive.py. Никакого настоящего журнала — только --dir в
tmp_path, сеть не вызывается.
"""
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

OBS = Path(__file__).resolve().parents[3] / "tools" / "memory" / "obsarchive.py"
TIMEOUT = 60  # сек: дочерний python не должен висеть
DAY = 86400


def run(*args):
    return subprocess.run([sys.executable, str(OBS), *args],
                          capture_output=True, text=True, timeout=TIMEOUT)


def old_ts() -> float:
    return time.time() - 40 * DAY


def fresh_ts() -> float:
    return time.time() - DAY


def make(path: Path, text="тело\n", mtime=None, header=None):
    if header:
        path.write_text(f"---\n{header}\n---\n\n{text}", encoding="utf-8")
    else:
        path.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


@pytest.fixture
def journal(tmp_path):
    d = tmp_path / "journal"
    d.mkdir()
    return d


def manifest_path(journal: Path) -> Path:
    found = sorted((journal / "archive").glob(".obsarchive-*.json"))
    assert len(found) == 1, found
    return found[0]


def label_of(manifest: Path) -> str:
    return manifest.stem.removeprefix(".obsarchive-")


def old_date(days: int) -> str:
    return str(date.today() - timedelta(days=days))


# --- scan ----------------------------------------------------------------------------------------


def test_scan_counts_and_is_readonly(journal):
    make(journal / "old.md", mtime=old_ts())
    make(journal / "fresh.md", mtime=fresh_ts())
    make(journal / "dated-old.md", header=f"date: {old_date(31)}")
    make(journal / "nodate.md", mtime=old_ts())
    (journal / "archive").mkdir()
    (journal / "archive" / "prev.md").write_text("прежний\n", encoding="utf-8")
    (journal / "note.txt").write_text("не журнал\n", encoding="utf-8")
    proc = run("--dir", str(journal))
    assert proc.returncode == 0, proc.stderr
    assert "всего 5" in proc.stdout  # note.txt — запись журнала; archive/ не в счёт
    assert "старше 30 дней 3" in proc.stdout  # note.txt свежий по mtime
    assert "без даты в шапке 4" in proc.stdout  # old, fresh, nodate, note.txt — без шапки
    assert (journal / "old.md").exists() and (journal / "fresh.md").exists()
    assert sorted(p.name for p in (journal / "archive").iterdir()) == ["prev.md"]


def test_scan_default_command_and_days_override(journal):
    make(journal / "a.md", header=f"date: {old_date(3)}")
    make(journal / "b.md", header=f"date: {old_date(1)}")
    proc = run("scan", "--dir", str(journal), "--days", "2")
    assert proc.returncode == 0, proc.stderr
    assert "старше 2 дней 1" in proc.stdout


def test_missing_journal_refuses(tmp_path):
    proc = run("--dir", str(tmp_path / "absent"))
    assert proc.returncode != 0
    assert "не читается" in proc.stderr


# --- apply ---------------------------------------------------------------------------------------


def test_apply_moves_old_keeps_fresh_and_previous_archive(journal):
    old = old_ts()
    make(journal / "old.md", "старое тело\n", mtime=old)
    make(journal / "fresh.md", mtime=fresh_ts())
    (journal / "archive").mkdir()
    (journal / "archive" / "prev.md").write_text("прежний\n", encoding="utf-8")
    proc = run("apply", "--dir", str(journal))
    assert proc.returncode == 0, proc.stderr
    assert "перенесено 1" in proc.stdout and "осталось открытых 1" in proc.stdout
    assert not (journal / "old.md").exists()
    assert (journal / "fresh.md").exists()
    moved = journal / "archive" / "old.md"
    assert moved.read_text(encoding="utf-8") == "старое тело\n"
    assert (journal / "archive" / "prev.md").read_text(encoding="utf-8") == "прежний\n"
    data = json.loads(manifest_path(journal).read_text(encoding="utf-8"))
    entry = data["files"][0]
    assert entry["name"] == "old.md"
    assert entry["sha256"] == hashlib.sha256(moved.read_bytes()).hexdigest()
    assert abs(entry["mtime"] - old) < 1  # исходный mtime записан в манифест


def test_apply_without_header_uses_mtime(journal):
    make(journal / "old.md", mtime=old_ts())
    make(journal / "fresh.md", mtime=fresh_ts())
    proc = run("apply", "--dir", str(journal))
    assert proc.returncode == 0, proc.stderr
    assert (journal / "fresh.md").exists() and not (journal / "old.md").exists()
    assert (journal / "archive" / "old.md").exists()


def test_header_date_beats_mtime(journal):
    make(journal / "dated-old.md", header=f"date: {old_date(31)}", mtime=fresh_ts())
    make(journal / "dated-fresh.md", header=f"date: {date.today()}", mtime=old_ts())
    proc = run("apply", "--dir", str(journal))
    assert proc.returncode == 0, proc.stderr
    assert (journal / "dated-fresh.md").exists()      # дата шапки свежая — остаётся
    assert not (journal / "dated-old.md").exists()    # дата шапки старая — уходит
    assert (journal / "archive" / "dated-old.md").exists()


def test_apply_name_conflict_refuses_before_any_move(journal):
    make(journal / "old.md", "новое наблюдение\n", mtime=old_ts())
    (journal / "archive").mkdir()
    (journal / "archive" / "old.md").write_text("уже в архиве\n", encoding="utf-8")
    proc = run("apply", "--dir", str(journal))
    assert proc.returncode != 0
    assert "old.md" in proc.stderr
    assert (journal / "old.md").read_text(encoding="utf-8") == "новое наблюдение\n"
    assert (journal / "archive" / "old.md").read_text(encoding="utf-8") == "уже в архиве\n"
    assert not list((journal / "archive").glob(".obsarchive-*.json"))  # манифеста нет


def test_apply_nothing_old_is_noop(journal):
    make(journal / "fresh.md", mtime=fresh_ts())
    proc = run("apply", "--dir", str(journal))
    assert proc.returncode == 0, proc.stderr
    assert "перенесено 0" in proc.stdout
    assert not (journal / "archive").exists()  # пустой архив не заводится


def test_apply_creates_missing_archive(journal):
    make(journal / "old.md", mtime=old_ts())
    proc = run("apply", "--dir", str(journal))
    assert proc.returncode == 0, proc.stderr
    assert (journal / "archive" / "old.md").exists()


# --- review: разбор для дела реестра observation-archive -----------------------------------------


def review_out(tmp_path) -> Path:
    return tmp_path / "review-out"


def test_review_lists_all_fresh_first_and_moves_oldest(journal, tmp_path):
    """3 файла (40, 10 дней, без шапки со свежим mtime): last.md перечисляет все,
    свежие первыми; старший уезжает в archive/, манифест появляется."""
    make(journal / "old-dated.md", "старое наблюдение\n", header=f"date: {old_date(40)}")
    make(journal / "mid-dated.md", "среднее\n", header=f"date: {old_date(10)}")
    make(journal / "fresh-nodate.md", "свежая строка\n", mtime=fresh_ts())
    out = review_out(tmp_path)
    proc = run("review", "--dir", str(journal), "--out-dir", str(out))
    assert proc.returncode == 0, proc.stderr
    last = (out / "last.md").read_text(encoding="utf-8")
    assert last.index("fresh-nodate.md") < last.index("mid-dated.md") < last.index("old-dated.md")
    for snippet in ("свежая строка", "среднее", "старое наблюдение"):
        assert snippet in last, snippet
    assert (journal / "archive" / "old-dated.md").exists()
    assert (journal / "mid-dated.md").exists() and (journal / "fresh-nodate.md").exists()
    assert manifest_path(journal).exists()
    data = json.loads((out / "last.json").read_text(encoding="utf-8"))
    assert data["total"] == 3 and data["archived"] == 1
    assert data["label"] == label_of(manifest_path(journal))


def test_review_lists_and_moves_old_txt(journal, tmp_path):
    """review читает *.md и *.txt; старый *.txt переносится, как *.md (ревью #645:
    иначе текстовые записи копятся в журнале вечно)."""
    make(journal / "old-note.txt", "текстовая заметка\n", mtime=old_ts())
    out = review_out(tmp_path)
    proc = run("review", "--dir", str(journal), "--out-dir", str(out))
    assert proc.returncode == 0, proc.stderr
    assert "текстовая заметка" in (out / "last.md").read_text(encoding="utf-8")
    data = json.loads((out / "last.json").read_text(encoding="utf-8"))
    assert data["total"] == 1 and data["archived"] == 1 and data["label"]
    assert not (journal / "old-note.txt").exists()
    assert (journal / "archive" / "old-note.txt").is_file()


def test_review_truncates_long_first_line(journal, tmp_path):
    long_line = "Д" * 400
    make(journal / "long.md", long_line + "\n")
    proc = run("review", "--dir", str(journal), "--out-dir", str(review_out(tmp_path)))
    assert proc.returncode == 0, proc.stderr
    entry = next(line for line in (review_out(tmp_path) / "last.md")
                 .read_text(encoding="utf-8").splitlines() if "long.md" in line)
    assert long_line not in entry and "…" in entry


def test_review_unreadable_body_keeps_entry(journal, tmp_path):
    """Тело не читается (не UTF-8): запись остаётся в разборе, строка тела пустая."""
    path = journal / "broken.md"
    path.write_bytes(b"\xff\xfe{" * 20)
    os.utime(path, (fresh_ts(), fresh_ts()))
    out = review_out(tmp_path)
    proc = run("review", "--dir", str(journal), "--out-dir", str(out))
    assert proc.returncode == 0, proc.stderr
    last = (out / "last.md").read_text(encoding="utf-8")
    assert "broken.md" in last
    data = json.loads((out / "last.json").read_text(encoding="utf-8"))
    assert data["total"] == 1 and data["archived"] == 0  # свежая — не переносится


def test_review_name_conflict_refuses_but_last_md_written(journal, tmp_path):
    make(journal / "old.md", "новое наблюдение\n", mtime=old_ts())
    (journal / "archive").mkdir()
    (journal / "archive" / "old.md").write_text("уже в архиве\n", encoding="utf-8")
    out = review_out(tmp_path)
    proc = run("review", "--dir", str(journal), "--out-dir", str(out))
    assert proc.returncode == 2
    assert (journal / "old.md").read_text(encoding="utf-8") == "новое наблюдение\n"  # не перенесён
    assert not list((journal / "archive").glob(".obsarchive-*.json"))  # манифеста нет
    last = (out / "last.md").read_text(encoding="utf-8")
    assert "отказ" in last and "old.md" in last
    data = json.loads((out / "last.json").read_text(encoding="utf-8"))
    assert data["archived"] == 0 and data["label"] is None


def test_review_empty_journal_is_ok(journal, tmp_path):
    out = review_out(tmp_path)
    proc = run("review", "--dir", str(journal), "--out-dir", str(out))
    assert proc.returncode == 0, proc.stderr
    assert "наблюдений нет" in proc.stdout
    data = json.loads((out / "last.json").read_text(encoding="utf-8"))
    assert data["total"] == 0 and data["archived"] == 0


def test_review_missing_journal_refuses(tmp_path):
    proc = run("review", "--dir", str(tmp_path / "absent"),
               "--out-dir", str(tmp_path / "out"))
    assert proc.returncode == 2
    assert "не читается" in proc.stderr


def test_review_default_out_dir_from_xdg_state(journal, tmp_path):
    make(journal / "a.md", mtime=fresh_ts())
    state = tmp_path / "xdg-state"
    env = {**os.environ, "XDG_STATE_HOME": str(state)}
    proc = subprocess.run([sys.executable, str(OBS), "review", "--dir", str(journal)],
                          capture_output=True, text=True, timeout=TIMEOUT, env=env, check=False)
    assert proc.returncode == 0, proc.stderr
    assert (state / "hw-run" / "observation-archive" / "last.md").exists()


# --- restore -------------------------------------------------------------------------------------


def test_restore_returns_bytes_and_mtime(journal):
    body = "наблюдение\n" * 20
    old = old_ts()
    make(journal / "old.md", body, mtime=old)
    run("apply", "--dir", str(journal))
    assert not (journal / "old.md").exists()
    label = label_of(manifest_path(journal))
    proc = run("restore", "--dir", str(journal), "--label", label)
    assert proc.returncode == 0, proc.stderr
    assert "восстановлено 1" in proc.stdout
    assert (journal / "old.md").read_text(encoding="utf-8") == body  # побайтно
    assert not (journal / "archive" / "old.md").exists()
    assert abs((journal / "old.md").stat().st_mtime - old) < 1  # mtime возвращён
    assert manifest_path(journal).exists()  # манифест остаётся как история


def test_restore_missing_label_refuses(journal):
    make(journal / "a.md", mtime=old_ts())
    proc = run("restore", "--dir", str(journal), "--label", "nope")
    assert proc.returncode != 0
    assert "nope" in proc.stderr


def test_restore_requires_label(journal):
    proc = run("restore", "--dir", str(journal))
    assert proc.returncode != 0


def test_restore_sha_mismatch_refuses_before_any_move(journal):
    make(journal / "old.md", "тело\n", mtime=old_ts())
    run("apply", "--dir", str(journal))
    archived = journal / "archive" / "old.md"
    archived.write_text("подменённое\n", encoding="utf-8")
    label = label_of(manifest_path(journal))
    proc = run("restore", "--dir", str(journal), "--label", label)
    assert proc.returncode != 0
    assert not (journal / "old.md").exists()  # отказ до переносов
    assert archived.exists()


def test_restore_name_conflict_refuses_before_any_move(journal):
    make(journal / "old.md", mtime=old_ts())
    run("apply", "--dir", str(journal))
    make(journal / "old.md", "новое с тем же именем\n")  # свежая запись заняла имя
    label = label_of(manifest_path(journal))
    proc = run("restore", "--dir", str(journal), "--label", label)
    assert proc.returncode != 0
    assert (journal / "old.md").read_text(encoding="utf-8") == "новое с тем же именем\n"
    assert (journal / "archive" / "old.md").exists()


def test_restore_after_partial_apply_returns_moved_and_skips_unmoved(journal, monkeypatch):
    """Возврат Codex на bac31b9e: EIO на втором переносе — restore по выданной метке
    обязан вернуть первый файл, а не отказать из-за второго, который не уехал."""
    sys.path.insert(0, str(OBS.parent))
    try:
        import obsarchive
    finally:
        sys.path.pop(0)
    make(journal / "a.md", "alpha\n", mtime=old_ts())
    make(journal / "b.md", "beta\n", mtime=old_ts())
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(5, "Input/output error")
        return real_replace(src, dst)

    monkeypatch.setattr(obsarchive.os, "replace", flaky_replace)
    with pytest.raises(SystemExit) as failed:
        obsarchive.main(["apply", "--dir", str(journal)])
    assert failed.value.code != 0
    monkeypatch.setattr(obsarchive.os, "replace", real_replace)
    moved = [n for n in ("a.md", "b.md") if (journal / "archive" / n).exists()]
    assert len(moved) == 1
    proc = run("restore", "--dir", str(journal), "--label", label_of(manifest_path(journal)))
    assert proc.returncode == 0, proc.stderr
    assert (journal / "a.md").read_text() == "alpha\n"
    assert (journal / "b.md").read_text() == "beta\n"
    assert not (journal / "archive" / "a.md").exists()
    assert not (journal / "archive" / "b.md").exists()
