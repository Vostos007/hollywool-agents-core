"""memmigrate: внешнее поведение CLI plan/apply/apply-all на учебных папках.

Тесты зовут код так, как зовёт пользователь: subprocess к memmigrate.py.
Никакой сети и никаких записей в настоящий gbrain: put-команда подменяется
скриптом из tmp, который пишет вызовы в журнал и завершается rc 0 или rc 6
(FAIL-ME в теле страницы → rc 6). В тестах отказа подставная команда ещё и
портит снимок либо мешает переносу файла — чтобы проверить откат.
"""
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
MEMMIGRATE = ROOT / "tools" / "memory" / "memmigrate.py"
FIXTURE = ROOT / "tools" / "memory" / "tests" / "fixtures" / "memory"
TIMEOUT = 60  # сек: дочерний python не должен висеть
PROJECT = "projtest"

sys.path.insert(0, str(ROOT / "tools" / "memory"))
import memmigrate  # noqa: E402  — юнит-проверки run_put внизу файла


def run(*args, home=None):
    env = dict(os.environ)
    if home is not None:
        env["HOME"] = str(home)
    return subprocess.run(
        [sys.executable, str(MEMMIGRATE), *args],
        capture_output=True, text=True, timeout=TIMEOUT, env=env,
    )


def snapshot(folder: Path):
    """Относительные пути -> байты; всё внутри .archive не входит."""
    out = {}
    for p in sorted(folder.rglob("*")):
        if not p.is_file() or ".archive" in p.parts:
            continue
        out[p.relative_to(folder).as_posix()] = p.read_bytes()
    return out


def archive_all(folder: Path):
    """Все файлы всех каталогов внутри .archive -> пути от корня папки -> байты."""
    root = folder / ".archive"
    out = {}
    if not root.is_dir():
        return out
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[p.relative_to(folder).as_posix()] = p.read_bytes()
    return out


def nothing_lost(folder: Path, before: dict):
    """Каждый исходный файл жив в папке, либо лежит в снимке или в -migrated;
    новых живых файлов нет. Байты архивных копий совпадают с исходными."""
    after = snapshot(folder)
    arch = archive_all(folder)
    assert set(after) <= set(before), "в живой папке появились новые файлы"
    for rel, data in before.items():
        spots = [k for k in arch if k.endswith("/" + rel) and arch[k] == data]
        assert rel in after or spots, f"файл исчез без архива: {rel}"


@pytest.fixture
def memory(tmp_path, monkeypatch):
    """Учебная папка + тестовый дом: ~/exists/notes.md существует."""
    dest = tmp_path / "memory"
    shutil.copytree(FIXTURE, dest)
    home = tmp_path / "home"
    (home / "exists").mkdir(parents=True)
    (home / "exists" / "notes.md").write_text("alive\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    return dest


def make_fake_put(tmp_path, name="fake_put.py"):
    """Подставная put-команда: slug каждой страницы в журнал; FAIL-ME → rc 6."""
    log = tmp_path / f"{name}.log"
    script = tmp_path / name
    script.write_text(
        "import pathlib, sys\n"
        "page = pathlib.Path(sys.argv[1])\n"
        "text = page.read_text(encoding='utf-8')\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as fh:\n"
        "    slug = ''\n"
        "    for ln in text.splitlines():\n"
        "        if ln.startswith('slug:'):\n"
        "            slug = ln.split(':', 1)[1].strip()\n"
        "    fh.write(slug + '\\n')\n"
        "if 'FAIL-ME' in text:\n"
        "    print('FAIL read-back: content mismatch', file=sys.stderr)\n"
        "    sys.exit(6)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    return f"python3 {shlex.quote(str(script))}", log


def applied_labels(folder: Path):
    """(метка снимка memclean, имя каталога переносов); копии изменённых файлов,
    которые restore держит в <метка>-pre-restore-*, не в счёт."""
    labels = sorted(p.name for p in (folder / ".archive").iterdir() if p.is_dir())
    mig = [name for name in labels if name.endswith("-migrated")]
    snap = [name for name in labels
            if not name.endswith("-migrated") and "-pre-restore-" not in name]
    return snap, mig


def index_lines(folder: Path):
    text = (folder / "MEMORY.md").read_text(encoding="utf-8")
    return [ln for ln in text.splitlines() if ln.startswith("- [")]


# ---------------------------------------------------------------- plan


def test_plan_readonly(memory):
    before = snapshot(memory)
    r = run("plan", "--dir", str(memory), "--project", PROJECT,
            home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    assert snapshot(memory) == before, "plan изменил файлы"


def test_plan_json_groups_and_slugs(memory):
    r = run("plan", "--dir", str(memory), "--project", PROJECT, "--json",
            home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    report = json.loads(r.stdout)
    groups = report["groups"]
    assert groups["preference"]["count"] == 9  # 12 без 3 stale-дублей
    assert groups["fact"]["count"] == 3  # факт с мёртвым путём тоже переносится
    assert groups["unknown"]["count"] == 0
    assert groups["stale"]["count"] == 6  # 4 записи с причинами + 2 копии индекса
    slugs = {e["slug"] for e in groups["fact"]["examples"]}
    assert slugs == {
        f"memory/{PROJECT}/project_dead_path",
        f"memory/{PROJECT}/project_hypothesis_fact",
        f"memory/{PROJECT}/project_verified_fact",
    }
    for group in groups.values():
        assert len(group["examples"]) <= 5
    assert len(groups["preference"]["examples"]) == 5, "примеры не обрезаны до 5"


def test_plan_summary_text(memory):
    r = run("plan", "--dir", str(memory), "--project", PROJECT,
            home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    assert "Проект: " + PROJECT in r.stdout
    assert "preference (до 60 в индексе остаются, остальные — в gbrain): 9" in r.stdout
    assert "fact (в gbrain): 3" in r.stdout
    assert "stale (в архив): 6" in r.stdout
    assert f"memory/{PROJECT}/project_hypothesis_fact" in r.stdout
    assert "до 5 примеров" in r.stdout


def test_plan_missing_dir(tmp_path):
    r = run("plan", "--dir", str(tmp_path / "nope"), "--project", PROJECT)
    assert r.returncode != 0


# ---------------------------------------------------------------- защита флага


def test_apply_requires_allow_flag(memory):
    before = snapshot(memory)
    r = run("apply", "--dir", str(memory), "--project", PROJECT)
    assert r.returncode != 0
    assert "--allow-claude-projects" in r.stderr
    assert snapshot(memory) == before, "apply без флага менял файлы"
    assert not (memory / ".archive").exists()


def test_apply_all_requires_allow_flag(tmp_path):
    root = tmp_path / "projects"
    memdir = root / "alpha" / "memory"
    memdir.mkdir(parents=True)
    (memdir / "MEMORY.md").write_text("# Memory Index\n", encoding="utf-8")
    r = run("apply-all", "--root", str(root))
    assert r.returncode != 0
    assert not (memdir / ".archive").exists()


# ---------------------------------------------------------------- apply


def test_apply_migrates_facts_and_keeps_file_set(memory, tmp_path):
    put_cmd, log = make_fake_put(tmp_path)
    before = snapshot(memory)
    r = run("apply", "--dir", str(memory), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", put_cmd,
            home=memory.parent / "home")
    assert r.returncode == 0, r.stderr

    snaps, migs = applied_labels(memory)
    assert len(snaps) == 1 and len(migs) == 1
    label, mig_name = snaps[0], migs[0]
    mig_dir = memory / ".archive" / mig_name

    # ни один файл не исчез: живой, в снимке или в архиве переносов
    nothing_lost(memory, before)

    # все fact-записи в -migrated, в живой папке их нет; факт с мёртвым путём —
    # тоже (мёртвый путь не причина архивации)
    for rel in ("project_hypothesis_fact.md", "project_verified_fact.md",
                "project_dead_path.md"):
        assert (mig_dir / rel).is_file(), f"{rel} не в архиве переносов"
        assert not (memory / rel).is_file(), f"{rel} остался в живой папке"

    # строк перенесённых записей в индексе нет, preference на месте
    joined = "\n".join(index_lines(memory))
    assert "project_hypothesis_fact" not in joined
    assert "project_verified_fact" not in joined
    assert "feedback_short_replies" in joined

    # журнал подставной команды: все три slugs записывались
    logged = set(log.read_text(encoding="utf-8").splitlines())
    assert {
        f"memory/{PROJECT}/project_hypothesis_fact",
        f"memory/{PROJECT}/project_verified_fact",
        f"memory/{PROJECT}/project_dead_path",
    } <= logged
    # ADR 0002: локально остаются только предпочтения из индекса; всё остальное
    # живое (не stale) ушло в gbrain — ни одна перенесённая запись не в индексе
    for slug in logged:
        assert slug.rsplit("/", 1)[-1] not in joined, f"{slug} перенесён, но в индексе"
    live_md = {p.name for p in memory.glob("*.md") if p.name != "MEMORY.md"}
    for name in live_md:
        assert name[:-3] in joined or name.startswith(("MEMORY", "INDEX")), \
            f"{name} остался локально вне индекса"

    report = json.loads((mig_dir / "REPORT.json").read_text(encoding="utf-8"))
    assert report["label"] == label, "метка снимка memclean не в отчёте"
    assert report["project"] == PROJECT
    assert {e["slug"] for e in report["migrated"]} == logged
    assert report["not_migrated"] == []
    assert f"REPORT.json" in r.stdout
    assert label in r.stdout, "метка отката не в сводке"


def test_apply_lowercases_slug(memory, tmp_path):
    put_cmd, log = make_fake_put(tmp_path)
    (memory / "Project_Mixed.md").write_text(
        "---\nname: project_mixed\ndescription: регистр в имени файла\n"
        "metadata:\n  type: project\n---\n\nтело\n",
        encoding="utf-8",
    )
    r = run("apply", "--dir", str(memory), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", put_cmd,
            home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    assert f"memory/{PROJECT}/project_mixed" in \
        log.read_text(encoding="utf-8").splitlines()


def test_apply_put_failure_rolls_back_folder(memory, tmp_path):
    """Задача #199, круг 2: отказ put — «всё или откат»: живая папка возвращается
    к снимку побайтно, код ≠ 0, REPORT перечисляет отказ."""
    put_cmd, log = make_fake_put(tmp_path)
    (memory / "project_boom.md").write_text(
        "---\nname: project_boom\ndescription: запись с отказом put\n"
        "metadata:\n  type: project\n---\n\nТело FAIL-ME\n",
        encoding="utf-8",
    )
    before = snapshot(memory)
    r = run("apply", "--dir", str(memory), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", put_cmd,
            home=memory.parent / "home")
    assert r.returncode != 0, "отказ put не изменил итоговый код"
    assert snapshot(memory) == before, "после отказа put папка не возвращена к снимку"
    assert f"memory/{PROJECT}/project_boom" in \
        log.read_text(encoding="utf-8").splitlines()

    snaps, migs = applied_labels(memory)
    assert len(snaps) == 1 and len(migs) == 1
    label = snaps[0]
    report = json.loads(
        (memory / ".archive" / migs[0] / "REPORT.json").read_text(encoding="utf-8"))
    assert report["rolled_back"] is True, "в отчёте нет отметки отката"
    failed = [e for e in report["not_migrated"] if e["file"] == "project_boom.md"]
    assert len(failed) == 1
    assert failed[0]["rc"] == 6
    assert failed[0]["stderr"] == "FAIL read-back: content mismatch"
    assert failed[0]["slug"] == f"memory/{PROJECT}/project_boom"
    assert "project_boom" in r.stdout, "не перенесённая запись не в сводке"
    assert f"откат: папка возвращена к снимку {label}" in r.stdout.lower(), \
        "в сводке нет строки отката"
    assert report["migrated"] == [], "отказ на первой записи — страницы не писались"


def test_apply_put_failure_restores_folder_without_index(memory, tmp_path):
    """Задача #199, круг 3: индекса MEMORY.md до migrate не было — apply его
    создаёт, отказ put откатывает и созданное: живая папка (кроме .archive)
    побайтно равна состоянию до migrate, MEMORY.md нет, rolled_back=true."""
    put_cmd, log = make_fake_put(tmp_path)
    (memory / "MEMORY.md").unlink()
    (memory / "project_boom.md").write_text(
        "---\nname: project_boom\ndescription: запись с отказом put\n"
        "metadata:\n  type: project\n---\n\nТело FAIL-ME\n",
        encoding="utf-8",
    )
    before = snapshot(memory)
    assert "MEMORY.md" not in before
    r = run("apply", "--dir", str(memory), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", put_cmd,
            home=memory.parent / "home")
    assert r.returncode != 0, "отказ put не изменил итоговый код"
    assert snapshot(memory) == before, \
        "живая папка после отката не побайтно равна состоянию до migrate"
    assert not (memory / "MEMORY.md").exists(), \
        "созданный apply'ем индекс остался в живой папке"
    snaps, migs = applied_labels(memory)
    report = json.loads(
        (memory / ".archive" / migs[0] / "REPORT.json").read_text(encoding="utf-8"))
    assert report["rolled_back"] is True, "в отчёте нет отметки отката"
    assert f"откат: папка возвращена к снимку {snaps[0]}" in r.stdout.lower()
    assert f"memory/{PROJECT}/project_boom" in \
        log.read_text(encoding="utf-8").splitlines()
    kept = [p.name for p in (memory / ".archive").glob("*-pre-restore-*")]
    assert kept, "созданный apply'ем файл не сохранён перед снятием"
    assert (memory / ".archive" / kept[0] / "MEMORY.md").is_file()


def test_rollback_mismatch_is_not_success(tmp_path, monkeypatch):
    """Задача #199, круг 3 (юнит, вброс отказа): restore не смог вернуть один
    файл (конкурентный писатель) — rollback_folder даёт ok=False с причиной,
    то есть rolled_back в отчёте не станет true."""
    import memclean
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "MEMORY.md").write_text(
        "# Memory Index\n\n- [p1](p1.md)\n- [Призрак](ghost.md)\n",
        encoding="utf-8")
    (mem / "p1.md").write_text(
        "---\nname: p1\ndescription: предпочтение\nmetadata:\n  type: user\n"
        "---\n\nтело\n", encoding="utf-8")
    stats = memclean.run_apply(mem, memclean.DEFAULT_MAX_LINES, allow_claude=True)
    victim = mem / "MEMORY.md"
    real_copy2 = memclean.shutil.copy2

    def skip_victim(src, dst, *a, **k):
        if str(dst) == str(victim):
            return  # восстановление этого файла сорвалось, папка не равна снимку
        return real_copy2(src, dst, *a, **k)

    monkeypatch.setattr(memclean.shutil, "copy2", skip_victim)
    res = memmigrate.rollback_folder(mem, stats["label"])
    assert res["ok"] is False, "расхождение со снимком посчитано успехом"
    assert "MEMORY.md" in res["error"]


def test_apply_put_failure_on_displaced_record_rolls_back(memory, tmp_path):
    """Отказ put на записи, вытесненной memclean за предел индекса (живого файла
    уже нет, только снимок): папка возвращается к снимку побайтно, REPORT
    перечисляет записанные до отказа страницы gbrain (ручная уборка) и отказ."""
    put_cmd, log = make_fake_put(tmp_path)
    for i in range(70):
        body = f"тело {i}" + ("\nFAIL-ME" if i == 60 else "")
        (memory / f"feedback_bulk_{i:02d}.md").write_text(
            f"---\nname: bulk {i}\n"
            f"description: {hashlib.sha256(str(i).encode()).hexdigest()}\n"
            f"metadata:\n  type: feedback\n---\n\n{body}\n",
            encoding="utf-8",
        )
    before = snapshot(memory)
    r = run("apply", "--dir", str(memory), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", put_cmd,
            home=memory.parent / "home")
    assert r.returncode != 0, "отказ put не изменил итоговый код"
    assert snapshot(memory) == before, \
        "после отказа на вытесненной записи папка не вернулась к снимку"
    nothing_lost(memory, before)

    snaps, migs = applied_labels(memory)
    label = snaps[0]
    report = json.loads(
        (memory / ".archive" / migs[0] / "REPORT.json").read_text(encoding="utf-8"))
    assert report["rolled_back"] is True
    failed = report["not_migrated"]
    assert [e["file"] for e in failed] == ["feedback_bulk_60.md"]
    assert failed[0]["from"] == "snapshot", "отказ не на вытесненной записи"
    assert failed[0]["rc"] == 6
    assert "feedback_bulk_60.md" in r.stdout
    assert f"откат: папка возвращена к снимку {label}" in r.stdout.lower()

    written = {e["slug"] for e in report["migrated"]}
    assert written, "записанные до отказа страницы не перечислены в отчёте"
    logged = set(log.read_text(encoding="utf-8").splitlines())
    assert written | {failed[0]["slug"]} <= logged
    assert "ручн" in r.stdout, "сводка не говорит про ручную уборку страниц gbrain"


def test_apply_rollback_failure_is_reported(memory, tmp_path):
    """Откат сам не удался (снимок испорчен во время переноса): отчёт всё равно
    пишется, сводка говорит «Откат НЕ выполнен» и как вернуть руками, код ≠ 0."""
    script = tmp_path / "sabotage_put.py"
    script.write_text(
        "import pathlib, sys\n"
        "mem = pathlib.Path(sys.argv[1])\n"
        "for manifest in mem.glob('.archive/*/MANIFEST.json'):\n"
        "    manifest.write_text('{}', encoding='utf-8')\n"
        "print('sabotage: snapshot spoiled', file=sys.stderr)\n"
        "sys.exit(7)\n",
        encoding="utf-8",
    )
    put_cmd = f"python3 {shlex.quote(str(script))} {shlex.quote(str(memory))}"
    r = run("apply", "--dir", str(memory), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", put_cmd,
            home=memory.parent / "home")
    assert r.returncode != 0
    assert "Откат НЕ выполнен" in r.stdout, "сбой отката не назван в сводке"
    assert "memclean.py restore" in r.stdout, "нет ручного пути отката"
    _, migs = applied_labels(memory)
    report = json.loads(
        (memory / ".archive" / migs[0] / "REPORT.json").read_text(encoding="utf-8"))
    assert report["rolled_back"] is False
    assert report["rollback"]["ok"] is False and report["rollback"]["error"]
    assert report["not_migrated"][0]["rc"] == 7


def test_apply_post_write_failure_lists_page_for_cleanup(memory, tmp_path):
    """Сбой после записи (файл не перенёсся в архив): страница уже в gbrain —
    отчёт относит её к страницам для ручной уборки; папка возвращена к снимку."""
    script = tmp_path / "mkdir_put.py"
    script.write_text(
        "import pathlib, sys\n"
        "mem = pathlib.Path(sys.argv[1])\n"
        "page = pathlib.Path(sys.argv[2]).read_text(encoding='utf-8')\n"
        "slug = next(ln.split(':', 1)[1].strip() for ln in page.splitlines()\n"
        "            if ln.startswith('slug:'))\n"
        "if slug.endswith('project_dead_path'):  # первая запись переноса\n"
        "    for mig in mem.glob('.archive/*-migrated'):\n"
        "        (mig / 'project_dead_path.md').mkdir()  # перенос файла сорвётся\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    put_cmd = f"python3 {shlex.quote(str(script))} {shlex.quote(str(memory))}"
    before = snapshot(memory)
    r = run("apply", "--dir", str(memory), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", put_cmd,
            home=memory.parent / "home")
    assert r.returncode != 0
    assert snapshot(memory) == before, "после сбоя после записи папка не вернулась к снимку"
    _, migs = applied_labels(memory)
    report = json.loads(
        (memory / ".archive" / migs[0] / "REPORT.json").read_text(encoding="utf-8"))
    assert report["rolled_back"] is True
    failed = report["not_migrated"]
    assert [e["file"] for e in failed] == ["project_dead_path.md"]
    assert failed[0]["rc"] is None and "после записи" in failed[0]["stderr"]
    assert failed[0]["page_in_gbrain"] is True, "страница в gbrain, а в отчёте её нет"
    assert report["migrated"] == []
    assert "Записано в gbrain до отказа страниц: 1" in r.stdout
    assert "project_dead_path.md" in r.stdout


def test_apply_refuses_without_snapshot(memory, tmp_path):
    put_cmd, _ = make_fake_put(tmp_path)
    (memory / ".archive").write_text("не каталог\n", encoding="utf-8")
    before = snapshot(memory)
    r = run("apply", "--dir", str(memory), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", put_cmd,
            home=memory.parent / "home")
    assert r.returncode != 0
    assert "снимок" in (r.stderr + r.stdout).lower()
    assert snapshot(memory) == before, "apply без снимка менял файлы"


def record(name, desc, mtype="project"):
    return (f"---\nname: {name}\ndescription: {desc}\nmetadata:\n  type: {mtype}\n---\n\n"
            f"тело {name}\n")


def test_apply_refuses_on_slug_collision_untouched(memory, tmp_path):
    """Разные записи дают один slug (Note.md и note.md; то же имя в подпапке):
    отказ до любых изменений папки, с перечнем, put не вызывается."""
    put_cmd, log = make_fake_put(tmp_path)
    (memory / "Note.md").write_text(record("note_upper", "первая запись"),
                                     encoding="utf-8")
    (memory / "note.md").write_text(record("note_lower", "вторая запись"),
                                     encoding="utf-8")
    note = (memory / "Note.md").read_text(encoding="utf-8")
    case_pair = note.startswith("---\nname: note_upper")
    (memory / "sub").mkdir()
    (memory / "sub" / "project_note.md").write_text(
        record("note_sub", "запись в подпапке"), encoding="utf-8")
    (memory / "project_note.md").write_text(record("note_root", "запись в корне"),
                                               encoding="utf-8")
    before = snapshot(memory)
    r = run("apply", "--dir", str(memory), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", put_cmd,
            home=memory.parent / "home")
    assert r.returncode != 0, "совпадение slug не остановило apply"
    assert snapshot(memory) == before, "при отказе по slug папка изменена"
    assert not (memory / ".archive").exists(), "при отказе по slug создан архив"
    assert not log.exists(), "put-команда вызывалась до отказа по slug"
    assert f"memory/{PROJECT}/project_note" in r.stderr
    assert "project_note.md, sub/project_note.md" in r.stderr, "перечень не полный"
    if case_pair:  # на файловой системе без регистра Note.md и note.md — один файл
        assert f"memory/{PROJECT}/note" in r.stderr
        assert "Note.md, note.md" in r.stderr


def test_apply_preferences_only(tmp_path, monkeypatch):
    memdir = tmp_path / "memory"
    memdir.mkdir()
    (memdir / "MEMORY.md").write_text("# Memory Index\n\n- [p1](p1.md)\n",
                                      encoding="utf-8")
    (memdir / "p1.md").write_text(
        "---\nname: p1\ndescription: предпочтение\nmetadata:\n  type: user\n---\n\nтело\n",
        encoding="utf-8")
    put_cmd, log = make_fake_put(tmp_path)
    r = run("apply", "--dir", str(memdir), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", put_cmd)
    assert r.returncode == 0, r.stderr
    assert not log.exists(), "put-команда вызывалась без фактов"
    snaps, migs = applied_labels(memdir)
    report = json.loads(
        (memdir / ".archive" / migs[0] / "REPORT.json").read_text(encoding="utf-8"))
    assert report["migrated"] == []
    assert report["not_migrated"] == []


# ---------------------------------------------------------------- --max-lines


def five_prefs(mem: Path):
    """Индекс с 5 предпочтениями (type: feedback) и сами записи; порядок — в индексе."""
    names = [f"feedback_rule_{i}" for i in range(5)]
    (mem / "MEMORY.md").write_text(
        "# Memory Index\n"
        + "".join(f"\n- [правило {i}]({n}.md)\n" for i, n in enumerate(names)),
        encoding="utf-8")
    for i, n in enumerate(names):
        (mem / f"{n}.md").write_text(
            f"---\nname: {n}\ndescription: правило {i}\n"
            f"metadata:\n  type: feedback\n---\n\nтело {i}\n",
            encoding="utf-8")
    return names


def make_saving_put(tmp_path):
    """put-команда: slug в журнал и страница целиком в tmp/pages (для шапки)."""
    pages = tmp_path / "pages"
    pages.mkdir()
    script = tmp_path / "save_put.py"
    script.write_text(
        "import pathlib, shutil, sys\n"
        "page = pathlib.Path(sys.argv[1])\n"
        "text = page.read_text(encoding='utf-8')\n"
        "slug = [l.split(':', 1)[1].strip() for l in text.splitlines()\n"
        "        if l.startswith('slug:')][0]\n"
        f"with open({str(tmp_path / 'save_put.log')!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(slug + '\\n')\n"
        "shutil.copy(page, pathlib.Path(" + repr(str(pages)) + ")\n"
        "           / (slug.replace('/', '__') + '.md'))\n"
        "sys.exit(0)\n",
        encoding="utf-8")
    return f"python3 {shlex.quote(str(script))}", pages


def read_mig_report(mem: Path) -> dict:
    """REPORT.json единственного каталога переносов папки."""
    _, migs = applied_labels(mem)
    assert len(migs) == 1
    return json.loads(
        (mem / ".archive" / migs[0] / "REPORT.json").read_text(encoding="utf-8"))


def test_apply_max_lines_displaces_indexed_prefs_verified(tmp_path):
    """#209: --max-lines 2 при 5 предпочтениях в индексе — остаются 2 строки-записи,
    3 переносятся в gbrain (стояли в индексе до переноса → verified/in-index),
    их файлы уходят в .archive, не удаляются; страницы put-команде — с verified."""
    mem = tmp_path / "memory"
    mem.mkdir()
    names = five_prefs(mem)
    put_cmd, pages = make_saving_put(tmp_path)
    before = snapshot(mem)
    r = run("apply", "--dir", str(mem), "--project", PROJECT,
            "--allow-claude-projects", "--max-lines", "2",
            "--put-cmd", put_cmd)
    assert r.returncode == 0, r.stderr

    lines = index_lines(mem)
    assert len(lines) == 2, "предел --max-lines не соблюдён"
    kept = {n for n in names if f"({n}.md)" in "\n".join(lines)}
    assert len(kept) == 2
    displaced = [n for n in names if n not in kept]
    assert len(displaced) == 3

    report = read_mig_report(mem)
    assert sorted(e["file"] for e in report["migrated"]) == \
        [f"{n}.md" for n in displaced]
    assert all(e["from"] == "snapshot" for e in report["migrated"])
    assert report["not_migrated"] == []

    for n in displaced:
        page = (pages / f"memory__{PROJECT}__{n}.md").read_text(encoding="utf-8")
        assert "\nstatus: verified\n" in page, n
        assert "\nstatus_basis: in-index\n" in page, n
    for n in kept:  # оставшиеся в индексе не переносились
        assert not (pages / f"memory__{PROJECT}__{n}.md").exists()

    nothing_lost(mem, before)
    for n in displaced:
        assert not (mem / f"{n}.md").is_file(), f"{n} остался в живой папке"


def test_apply_without_max_lines_keeps_all_five(tmp_path):
    """Без флага — как раньше: все 5 остаются в индексе, переносить нечего."""
    mem = tmp_path / "memory"
    mem.mkdir()
    five_prefs(mem)
    put_cmd, log = make_fake_put(tmp_path)
    r = run("apply", "--dir", str(mem), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", put_cmd)
    assert r.returncode == 0, r.stderr
    assert len(index_lines(mem)) == 5
    report = read_mig_report(mem)
    assert report["migrated"] == [] and report["not_migrated"] == []
    assert not log.exists(), "put-команда вызывалась без переноса"


def test_apply_max_lines_route_occupies_room(tmp_path):
    """Строка-маршрут на тематический индекс занимает место в пределе так же,
    как в memclean: маршрут + 1 запись при --max-lines 2, остальные 4 — в gbrain."""
    mem = tmp_path / "memory"
    mem.mkdir()
    names = five_prefs(mem)
    (mem / "INDEX_topics.md").write_text("# Темы\n", encoding="utf-8")
    with (mem / "MEMORY.md").open("a", encoding="utf-8") as fh:
        fh.write("- [Темы](INDEX_topics.md)\n")
    put_cmd, _ = make_fake_put(tmp_path)
    r = run("apply", "--dir", str(mem), "--project", PROJECT,
            "--allow-claude-projects", "--max-lines", "2",
            "--put-cmd", put_cmd)
    assert r.returncode == 0, r.stderr

    lines = index_lines(mem)
    assert len(lines) == 2
    assert "- [Темы](INDEX_topics.md)" in lines, "маршрут вытеснен из индекса"
    kept = [n for n in names if f"({n}.md)" in "\n".join(lines)]
    assert kept == [names[0]], "после маршрута место не поделено по порядку"
    report = read_mig_report(mem)
    assert sorted(e["file"] for e in report["migrated"]) == \
        [f"{n}.md" for n in names[1:]]


def test_apply_max_lines_bad_value_refused_untouched(tmp_path):
    """--max-lines 0 (и отрицательное, и не число) — отказ до любых изменений
    папки: байты те же, архива нет, put не вызывался."""
    mem = tmp_path / "memory"
    mem.mkdir()
    five_prefs(mem)
    put_cmd, log = make_fake_put(tmp_path)
    before = snapshot(mem)
    for bad in ("0", "-3", "abc"):
        r = run("apply", "--dir", str(mem), "--project", PROJECT,
                "--allow-claude-projects", "--max-lines", bad,
                "--put-cmd", put_cmd)
        assert r.returncode != 0, bad
        assert not log.exists(), bad
    assert snapshot(mem) == before, "папка изменилась при отказе по пределу"
    assert not (mem / ".archive").exists()


def test_apply_all_max_lines(tmp_path):
    """--max-lines доходит до apply-all: в обработанной папке 2 строки-записи,
    3 переносятся."""
    root = tmp_path / "projects"
    mem = root / "alpha" / "memory"
    mem.mkdir(parents=True)
    five_prefs(mem)
    put_cmd, log = make_fake_put(tmp_path)
    r = run("apply-all", "--root", str(root), "--allow-claude-projects",
            "--max-lines", "2", "--put-cmd", put_cmd)
    assert r.returncode == 0, r.stderr
    assert len(index_lines(mem)) == 2
    report = read_mig_report(mem)
    assert len(report["migrated"]) == 3
    logged = set(log.read_text(encoding="utf-8").splitlines())
    assert {e["slug"] for e in report["migrated"]} == logged


# ---------------------------------------------------------------- apply-all


REC_PREF = ("---\nname: p1\ndescription: предпочтение\n"
            "metadata:\n  type: user\n---\n\nтело\n")
REC_FACT = ("---\nname: f1\ndescription: факт\n"
            "metadata:\n  type: project\n---\n\nтело\n")
TRIO = {"MEMORY.md": "# Memory Index\n\n- [p1](p1.md)\n- [f1](f1.md)\n",
        "p1.md": REC_PREF, "f1.md": REC_FACT}


def build_root(tmp_path):
    root = tmp_path / "projects"

    def mk(name, files):
        mem = root / name / "memory"
        mem.mkdir(parents=True)
        for fname, text in files.items():
            (mem / fname).write_text(text, encoding="utf-8")
        return mem

    mk("alpha", TRIO)
    mk("-workspace-projects--demo-repository", TRIO)
    mk("scratchpad-proj", TRIO)
    mk("claude-tmp-1", TRIO)
    mk("hollow", {})          # пустая папка memory
    (root / "bare").mkdir()   # без memory
    return root


def test_apply_all_processes_and_skips(tmp_path):
    root = build_root(tmp_path)
    put_cmd, _ = make_fake_put(tmp_path)
    r = run("apply-all", "--root", str(root), "--allow-claude-projects",
            "--put-cmd", put_cmd)
    assert r.returncode == 0, r.stderr

    assert "проект alpha: перенесено 1, не перенесено 0" in r.stdout
    assert "проект demo-repository: перенесено 1, не перенесено 0" in r.stdout
    assert "Пропущено папок: 4" in r.stdout
    assert "Итого: папок 2, перенесено 2, не перенесено 0" in r.stdout

    for skipped in ("scratchpad-proj", "claude-tmp-1", "hollow"):
        assert not (root / skipped / "memory" / ".archive").exists(), \
            f"{skipped} обработан, хотя должен быть пропущен"
    for processed in ("alpha", "-workspace-projects--demo-repository"):
        memdir = root / processed / "memory"
        snaps, migs = applied_labels(memdir)
        assert len(snaps) == 1 and len(migs) == 1
        report = json.loads(
            (memdir / ".archive" / migs[0] / "REPORT.json").read_text(
                encoding="utf-8"))
        assert report["migrated"][0]["slug"] == (
            f"memory/{report['project']}/f1")
    demo_store = json.loads(
        (root / "-workspace-projects--demo-repository" / "memory" / ".archive"
         / sorted(p.name for p in (root / "-workspace-projects--demo-repository"
                                   / "memory" / ".archive").iterdir()
                  if p.name.endswith("-migrated"))[0]
         / "REPORT.json").read_text(encoding="utf-8"))
    assert demo_store["project"] == "demo-repository"


def test_apply_all_failure_sets_nonzero_exit(tmp_path):
    root = build_root(tmp_path)
    put_cmd, log = make_fake_put(tmp_path)
    boom = root / "alpha" / "memory" / "f_boom.md"
    boom.write_text(
        "---\nname: f_boom\ndescription: отказ\nmetadata:\n  type: project\n---\n\nFAIL-ME\n",
        encoding="utf-8")
    r = run("apply-all", "--root", str(root), "--allow-claude-projects",
            "--put-cmd", put_cmd)
    assert r.returncode != 0
    assert boom.is_file()
    assert f"memory/alpha/f_boom" in log.read_text(encoding="utf-8")


def test_apply_all_refused_folder_does_not_block_others(tmp_path):
    """Отказ по одной папке (совпадение slug) не мешает остальным; отказ виден в
    сводке и даёт ненулевой код."""
    root = build_root(tmp_path)
    put_cmd, log = make_fake_put(tmp_path)
    clash = root / "alpha" / "memory"
    (clash / "sub").mkdir()
    (clash / "sub" / "f1.md").write_text(record("f1_sub", "факт в подпапке"),
                                            encoding="utf-8")
    alpha_before = snapshot(clash)
    r = run("apply-all", "--root", str(root), "--allow-claude-projects",
            "--put-cmd", put_cmd)
    assert r.returncode != 0
    assert snapshot(clash) == alpha_before, "отказанная папка изменена"
    assert not (clash / ".archive").exists()
    assert "проект demo-repository: перенесено 1, не перенесено 0" in r.stdout
    assert "memory/demo-repository/f1" in log.read_text(encoding="utf-8")
    assert "memory/alpha/f1" not in log.read_text(encoding="utf-8")
    assert "memory/alpha/f1" in r.stderr and "sub/f1.md" in r.stderr
    assert str(clash) in r.stdout, "отказанная папка не названа в сводке"
    assert "Итого: папок 1, перенесено 1, не перенесено 0" in r.stdout


# ------------------------------------------------- юнит: дочерняя put-команда


def test_run_put_timeout(tmp_path, monkeypatch):
    hang = tmp_path / "hang.py"
    hang.write_text("import time; time.sleep(30)\n", encoding="utf-8")
    monkeypatch.setattr(memmigrate, "PUT_TIMEOUT_S", 2)
    rc, err = memmigrate.run_put(f"python3 {shlex.quote(str(hang))}",
                                 tmp_path / "page.md")
    assert rc is None
    assert "таймаут" in err


def test_run_put_spawn_failure(tmp_path):
    rc, err = memmigrate.run_put("memmigrate-missing-cmd-000", tmp_path / "page.md")
    assert rc is None
    assert err


def test_apply_migrates_overflow_from_snapshot(memory, tmp_path):
    """Запись, вытесненная memclean за предел индекса, уходит в gbrain из снимка."""
    put_cmd, log = make_fake_put(tmp_path)
    for i in range(70):
        (memory / f"feedback_bulk_{i:02d}.md").write_text(
            f"---\nname: bulk {i}\ndescription: {hashlib.sha256(str(i).encode()).hexdigest()}\n"
            f"metadata:\n  type: feedback\n---\n\nтело {i}\n",
            encoding="utf-8")
    before = snapshot(memory)
    r = run("apply", "--dir", str(memory), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", put_cmd,
            home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    _, migs = applied_labels(memory)
    report = json.loads((memory / ".archive" / migs[0] / "REPORT.json").read_text(encoding="utf-8"))
    from_snap = [e for e in report["migrated"] if e["from"] == "snapshot"]
    assert from_snap, "вытесненные за предел записи не перенесены"
    logged = set(log.read_text(encoding="utf-8").splitlines())
    assert all(e["slug"] in logged for e in from_snap)
    assert len([ln for ln in index_lines(memory) if ln.startswith("- [")]) <= 60
    nothing_lost(memory, before)


def test_apply_marks_owner_preferences_verified_and_facts_hypothesis(memory, tmp_path):
    """Предпочтение из индекса MEMORY.md, вытесненное за предел, уходит в gbrain как
    verified с датой и описанием (его и так грузила каждая сессия); предпочтение вне
    индекса — hypothesis с status_basis preference-outside-index; факт — hypothesis."""
    pages = tmp_path / "pages"
    pages.mkdir()
    script = tmp_path / "save_put.py"
    script.write_text(
        "import pathlib, shutil, sys\n"
        "page = pathlib.Path(sys.argv[1])\n"
        "slug = [l.split(':', 1)[1].strip() for l in page.read_text(encoding='utf-8').splitlines()"
        " if l.startswith('slug:')][0]\n"
        f"shutil.copy(page, pathlib.Path({str(pages)!r}) / (slug.replace('/', '__') + '.md'))\n",
        encoding="utf-8")
    for i in range(90):
        (memory / f"feedback_bulk_{i:02d}.md").write_text(
            f"---\nname: bulk {i}\n"
            f"description: {hashlib.sha256(str(i).encode()).hexdigest()}\n"
            f"metadata:\n  type: feedback\n  modified: 2026-11-0{1 + i % 9}T10:00:00Z\n---\n\nтело {i}\n",
            encoding="utf-8")
    # 0..69 стоят в индексе до переноса (больше предела 60 — часть вытеснится), 70..89 — нет
    with (memory / "MEMORY.md").open("a", encoding="utf-8") as fh:
        for i in range(70):
            fh.write(f"- [bulk {i}](feedback_bulk_{i:02d}.md) — 05.11\n")
    r = run("apply", "--dir", str(memory), "--project", PROJECT,
            "--allow-claude-projects", "--put-cmd", f"python3 {shlex.quote(str(script))}",
            home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    saved = {p.name: p.read_text(encoding="utf-8") for p in pages.glob("*.md")}
    def bulk(i):
        return saved.get(f"memory__{PROJECT}__feedback_bulk_{i:02d}.md")
    indexed = [bulk(i) for i in range(70) if bulk(i)]
    outside = [bulk(i) for i in range(70, 90) if bulk(i)]
    facts = [t for n, t in saved.items() if "project_hypothesis_fact" in n]
    assert indexed, "ни одно вытесненное предпочтение из индекса не ушло в gbrain"
    assert outside, "ни одно предпочтение вне индекса не ушло в gbrain"
    for text in indexed:
        assert "\nstatus: verified\n" in text and "\nstatus_basis: in-index\n" in text
        # только дата: полный timestamp из modified не должен попасть в checked (#639)
        assert any(re.fullmatch(r"checked: 2026-11-0\d", line) for line in text.splitlines()), text
        assert "\ndescription: " in text, "описание записи не попало в шапку страницы"
    for text in outside:
        assert "\nstatus: hypothesis\n" in text, "запись вне индекса стала проверенной"
        assert "\nstatus_basis: preference-outside-index\n" in text
    assert facts and all("\nstatus: hypothesis\n" in t and "\nstatus_basis: fact\n" in t
                         for t in facts)


def test_broken_index_link_in_subfolder_does_not_verify_same_name_in_root(tmp_path):
    """Ревью #644: ссылка old/feedback_rule.md на несуществующий файл не подтверждает
    запись feedback_rule.md в корне — основание verified считается по пути."""
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "feedback_rule.md").write_text(
        "---\nname: rule\ndescription: правило\nmetadata:\n  type: feedback\n---\n\nтело\n",
        encoding="utf-8")
    (mem / "feedback_kept.md").write_text(
        "---\nname: kept\ndescription: в индексе\nmetadata:\n  type: feedback\n---\n\nтело\n",
        encoding="utf-8")
    (mem / "MEMORY.md").write_text(
        "# Индекс\n- [Старое](old/feedback_rule.md) — битая\n"
        "- [Живое](feedback_kept.md) — есть\n- [Вне](../outside.md) — вне папки\n",
        encoding="utf-8")
    (tmp_path / "outside.md").write_text("x\n", encoding="utf-8")
    assert memmigrate.indexed_relpaths(mem) == {"feedback_kept.md"}


def test_page_header_is_valid_yaml_with_colons_and_quotes(tmp_path):
    """Ревью #644: описание с «: », «#» и кавычками не ломает YAML-шапку страницы."""
    import yaml
    mem = tmp_path / "memory"
    mem.mkdir()
    desc = 'После блока: pull до push # не "force"'
    (mem / "feedback_colon.md").write_text(
        "---\nname: 'имя: с двоеточием'\ndescription: '" + desc.replace("'", "''")
        + "'\nmetadata:\n  type: feedback\n---\n\nтело\n", encoding="utf-8")
    rec = memmigrate.memclean.load_records(mem)["feedback_colon.md"]
    page = memmigrate.build_page(rec, "proj", "memory/proj/feedback_colon",
                                 today="2026-11-28", was_indexed=True)
    header = yaml.safe_load(page.split("---\n", 2)[1])
    assert header["description"] == desc
    assert header["title"] == "имя: с двоеточием"
    assert header["status"] == "verified" and header["status_basis"] == "in-index"


def test_tilde_index_link_inside_memory_matches_relative_and_gives_in_index(
    tmp_path, monkeypatch
):
    """#639: ссылка вида ~/memory/feedback_kept.md на существующую запись внутри
    папки памяти считается так же, как относительная ссылка, и даёт in-index."""
    monkeypatch.setenv("HOME", str(tmp_path))
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "feedback_kept.md").write_text(
        "---\nname: kept\ndescription: в индексе через тильду\n"
        "metadata:\n  type: feedback\n---\n\nтело\n",
        encoding="utf-8")
    (mem / "feedback_rel.md").write_text(
        "---\nname: rel\ndescription: в индексе относительно\n"
        "metadata:\n  type: feedback\n---\n\nтело\n",
        encoding="utf-8")
    (tmp_path / "outside.md").write_text("x\n", encoding="utf-8")
    (mem / "MEMORY.md").write_text(
        "# Индекс\n"
        "- [Тильда](~/memory/feedback_kept.md) — внутри папки\n"
        "- [Относительная](feedback_rel.md) — внутри папки\n"
        "- [Тильда битая](~/memory/missing.md) — нет файла\n"
        "- [Тильда вне](~/outside.md) — вне папки\n",
        encoding="utf-8")
    was_indexed = memmigrate.indexed_relpaths(mem)
    assert was_indexed == {"feedback_kept.md", "feedback_rel.md"}
    rec = memmigrate.memclean.load_records(mem)["feedback_kept.md"]
    page = memmigrate.build_page(
        rec, "proj", "memory/proj/feedback_kept",
        today="2026-11-28", was_indexed=rec.relpath in was_indexed)
    assert "\nstatus: verified\n" in page
    assert "\nstatus_basis: in-index\n" in page


def test_page_status_checked_priority_and_date_only():
    """#639 (заметка к строке 702): у предпочтения checked — metadata.checked,
    иначе дата правки (только дата, без времени), иначе день переноса; у факта — как был."""
    from types import SimpleNamespace as NS
    today = "2026-12-14"
    pref = NS(category="preference", checked="2026-10-05",
              meta={"modified": "2026-11-03T10:00:00Z"})
    assert memmigrate.page_status(pref, today, was_indexed=True) == (
        "verified", "2026-10-05", "in-index")
    pref = NS(category="preference", checked=None, meta={"modified": "2026-11-03T10:00:00Z"})
    assert memmigrate.page_status(pref, today, was_indexed=True) == (
        "verified", "2026-11-03", "in-index")
    assert memmigrate.page_status(pref, today) == (
        "hypothesis", "2026-11-03", "preference-outside-index")
    pref = NS(category="preference", checked=None, meta={})
    assert memmigrate.page_status(pref, today, was_indexed=True) == ("verified", today, "in-index")
    fact = NS(category="fact", checked=None, meta={"modified": "2026-11-03T10:00:00Z"})
    assert memmigrate.page_status(fact, today, was_indexed=True) == ("hypothesis", "", "fact")
