"""memclean: внешнее поведение CLI scan/apply/restore на учебной папке.

Тесты зовут код так, как зовёт пользователь: subprocess к memclean.py.
Никаких сетевых записей и никаких реальных папок памяти — только tmp_path.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
MEMCLEAN = ROOT / "tools" / "memory" / "memclean.py"
FIXTURE = ROOT / "tools" / "memory" / "tests" / "fixtures" / "memory"
TIMEOUT = 60  # сек: дочерний python не должен висеть


def run(*args, home=None):
    env = dict(os.environ)
    if home is not None:
        env["HOME"] = str(home)
    return subprocess.run(
        [sys.executable, str(MEMCLEAN), *args],
        capture_output=True, text=True, timeout=TIMEOUT, env=env,
    )


def snapshot(folder: Path):
    """Относительные пути -> байты; .archive не входит."""
    out = {}
    for p in sorted(folder.rglob("*")):
        if not p.is_file() or ".archive" in p.parts:
            continue
        out[p.relative_to(folder).as_posix()] = p.read_bytes()
    return out


def archive_files(folder: Path, label: str):
    """Файлы снимка (без MANIFEST.json) -> байты."""
    root = folder / ".archive" / label
    out = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name == "MANIFEST.json":
            continue
        out[p.relative_to(root).as_posix()] = p.read_bytes()
    return out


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


def entry_lines(index_text: str):
    return [ln for ln in index_text.splitlines() if ln.startswith("- [")]


# ---------------------------------------------------------------- scan


def test_scan_readonly(memory):
    before = snapshot(memory)
    r = run("scan", "--dir", str(memory), home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    assert snapshot(memory) == before, "scan изменил файлы"


def test_scan_summary_classes(memory):
    r = run("scan", "--dir", str(memory), home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    assert "preference 12" in r.stdout
    assert "fact 3" in r.stdout
    assert "копий индекса 2" in r.stdout


def test_scan_json_stale_breakdown(memory):
    r = run("scan", "--dir", str(memory), "--json", home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    report = json.loads(r.stdout)
    stale = {reason: set(files) for reason, files in report["stale"].items()}
    assert stale["no_frontmatter"] == {"no_header.md"}
    assert "dead_link" not in stale, \
        "мёртвый путь — только отчёт, не причина архивации"
    assert "project_dead_path.md" in report["gbrain_candidates"], \
        "факт с мёртвым путём остаётся кандидатом в gbrain"
    assert stale["duplicate_name"] == {"feedback_dup_name_b.md"}
    assert stale["duplicate_description"] == {
        "feedback_short_replies_copy.md", "feedback_near_dup_2.md",
    }
    assert set(stale["index_copy"]) == {
        "MEMORY.md.bak.20260101", "MEMORY.md.shortened",
    }


def test_scan_dead_links_listed(memory):
    r = run("scan", "--dir", str(memory), "--json", home=memory.parent / "home")
    report = json.loads(r.stdout)
    dead = {(d["file"], d["path"]) for d in report["dead_links"]}
    assert ("project_dead_path.md", "~/projects/ghost/notes.md") in dead
    assert ("project_dead_path.md", "/opt/ghost-tool/bin/config.yaml") in dead
    assert ("user_language.md", "~/exists/notes.md") not in dead, \
        "живая ссылка попала в мёртвые"


def test_scan_alive_absolute_path(tmp_path, monkeypatch):
    """Абсолютный путь, который существует, не считается мёртвым."""
    dest = tmp_path / "memory"
    shutil.copytree(FIXTURE, dest)
    live = tmp_path / "opt" / "real" / "bin"
    live.mkdir(parents=True)
    (live / "tool").write_text("x\n", encoding="utf-8")
    (dest / "project_live_abs.md").write_text(
        "---\nname: project_live_abs\ndescription: живой абсолютный путь\n"
        "metadata:\n  type: project\n---\n\nПуть: " + str(live / "tool") + "\n",
        encoding="utf-8",
    )
    r = run("scan", "--dir", str(dest), "--json")
    assert r.returncode == 0, r.stderr
    report = json.loads(r.stdout)
    dead = {d["file"] for d in report["dead_links"]}
    assert "project_live_abs.md" not in dead


def test_scan_survives_unreadable_dir(tmp_path):
    """Каталог без прав на проход не роняет scan: путь честно идёт в мёртвые."""
    dest = tmp_path / "memory"
    shutil.copytree(FIXTURE, dest)
    vault = tmp_path / ".dotdir" / "vault"  # точка-сегмент в пути — регресс
    (vault / "inner").mkdir(parents=True)
    (dest / "project_unreachable.md").write_text(
        "---\nname: project_unreachable\ndescription: непроходимый путь\n"
        "metadata:\n  type: project\n---\n\nПуть: "
        + str(vault / "inner" / "x.md") + "\n",
        encoding="utf-8",
    )
    os.chmod(vault, 0)
    try:
        r = run("scan", "--dir", str(dest), "--json")
        assert r.returncode == 0, r.stderr
        report = json.loads(r.stdout)
        dead = {d["file"] for d in report["dead_links"]}
        assert "project_unreachable.md" in dead
    finally:
        os.chmod(vault, 0o755)


def test_scan_outside_index_and_gbrain(memory):
    r = run("scan", "--dir", str(memory), "--json", home=memory.parent / "home")
    report = json.loads(r.stdout)
    assert "feedback_dup_name_b.md" in report["outside_index"]
    assert "feedback_ghost.md" not in json.dumps(report), \
        "призрачной записи на диске нет, строка индекса не файл"
    for cand in report["gbrain_candidates"]:
        assert cand.startswith(("project_", "reference_"))
    assert "project_hypothesis_fact.md" in report["gbrain_candidates"]


def test_index_copy_needs_extension_position(tmp_path):
    """review184: маркер копии привязан к позиции расширения — x.original.md и y.older.md
    живые записи, а не копии индекса; настоящие копии по-прежнему распознаются."""
    mem = build_folder(tmp_path, {
        "MEMORY.md": "# Memory Index\n\n## Записи\n"
                     "- [Икс](x.original.md)\n- [Игрек](y.older.md)\n",
        "x.original.md": pref("x_original", "original внутри слова, не маркер"),
        "y.older.md": pref("y_older", "older внутри слова, не маркер"),
        "MEMORY.md.orig": "# копия\n",
        "MEMORY.md.bak": "# копия\n",
        "MEMORY.shortened.md": "# копия\n",
        ".before-MEMORY.md": "# копия\n",
    })
    r = run("scan", "--dir", str(mem), "--json")
    assert r.returncode == 0, r.stderr
    report = json.loads(r.stdout)
    assert set(report["stale"]["index_copy"]) == {
        "MEMORY.md.orig", "MEMORY.md.bak", "MEMORY.shortened.md", ".before-MEMORY.md",
    }
    stale_names = {name for files in report["stale"].values() for name in files}
    assert "x.original.md" not in stale_names and "y.older.md" not in stale_names
    assert report["categories"]["preference"] == 2


# ---------------------------------------------------------------- apply


def test_apply_snapshots_everything_and_keeps_set(memory):
    before = snapshot(memory)
    r = run("apply", "--dir", str(memory), "--max-lines", "4",
            home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    label = sorted((memory / ".archive").iterdir())[0].name
    after = set(snapshot(memory))
    arch = set(archive_files(memory, label))
    assert before.keys() == after | arch, "множество файлов до != после ∪ архив"


def test_apply_archive_bytes_match_original(memory):
    before = snapshot(memory)
    r = run("apply", "--dir", str(memory), home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    label = sorted((memory / ".archive").iterdir())[0].name
    arch = archive_files(memory, label)
    for rel, data in before.items():
        assert arch.get(rel) == data, f"в снимке искажён {rel}"


def test_apply_moves_stale_and_overflow_to_archive(memory):
    r = run("apply", "--dir", str(memory), "--max-lines", "4",
            home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    after = set(snapshot(memory))
    for gone in (
        "no_header.md", "MEMORY.md.bak.20260101",
        "MEMORY.md.shortened", "feedback_dup_name_b.md",
        "feedback_short_replies_copy.md", "feedback_near_dup_2.md",
        "feedback_extra_02.md", "feedback_near_dup_1.md",
    ):
        assert gone not in after, f"{gone} остался в живой папке"
    assert "project_hypothesis_fact.md" in after, \
        "факт-кандидат gbrain должен остаться в папке"
    assert "project_dead_path.md" in after, \
        "запись с мёртвым путём не архивируется: путь бывает на сервере или в URL"


def test_apply_rebuilds_index_within_limit(memory):
    r = run("apply", "--dir", str(memory), "--max-lines", "4",
            home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    text = (memory / "MEMORY.md").read_text(encoding="utf-8")
    lines = entry_lines(text)
    # предел 4 считается по всем строкам-ссылкам: 1 маршрут на INDEX_*.md +
    # 3 строки-записи (см. докстринг memclean)
    assert len(lines) <= 4
    joined = "\n".join(lines)
    assert "feedback_short_replies.md" in joined
    assert "user_language.md" in joined
    assert "project_verified_fact.md" in joined, "verified-факт идёт в индекс"
    assert "project_hypothesis_fact.md" not in joined, \
        "hypothesis-факт не идёт в индекс"
    assert "feedback_ghost.md" not in joined, "мёртвая строка индекса снята"
    assert "INDEX_topic.md" in text, "строка-маршрут на тематический индекс сохранена"


def build_folder(tmp_path, files):
    dest = tmp_path / "memory"
    dest.mkdir()
    for fname, text in files.items():
        p = dest / fname
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return dest


def link_targets(folder: Path):
    """Цели строк-ссылок итогового индекса — в порядке следования."""
    text = (folder / "MEMORY.md").read_text(encoding="utf-8")
    return [re.search(r"\]\(([^)\s]+)\)", ln).group(1)
            for ln in entry_lines(text)]


def pref(name, desc):
    return (f"---\nname: {name}\ndescription: {desc}\nmetadata:\n  type: user\n---\n\n"
            f"тело {name}\n")


def pref_fm(name, desc, status=None, checked=None):
    """Запись с явным metadata.status; checked None — строки нет,
    "" — пустой checked, непустая строка — со значением."""
    meta = "  type: user"
    if status is not None:
        meta += f"\n  status: {status}"
    if checked is not None:
        meta += f"\n  checked: {checked}" if checked else "\n  checked:"
    return (f"---\nname: {name}\ndescription: {desc}\nmetadata:\n{meta}\n---\n\n"
            f"тело {name}\n")


def checked_date(text: str):
    """Значение metadata.checked из шапки записи."""
    m = re.search(r"^  checked: (.+)$", text, re.M)
    return m.group(1).strip() if m else None


INDEX_WITH_STALE_LINKS = (
    "# Memory Index\n\n"
    "## Тематические индексы\n"
    "- [Тематический индекс](INDEX_topic.md)\n"
    "## Записи\n"
    "- [Без шапки](no_header.md)\n"
    "- [Мёртвая ссылка](dead_path.md)\n"
    "- [Призрак](ghost.md)\n"
    "- [Первое](p1.md)\n"
    "- [Второе](p2.md)\n"
    "- [Третье](p3.md)\n"
)


def test_apply_index_links_all_exist_and_fit_limit(tmp_path):
    """Задача #199, круг 2: после apply индекс не ссылается на файлы, ушедшие в
    архив (stale-файл в момент пересборки ещё на диске), маршрут считается в пределе."""
    mem = build_folder(tmp_path, {
        "MEMORY.md": INDEX_WITH_STALE_LINKS,
        "INDEX_topic.md": "# Тематический индекс\n",
        "no_header.md": "текст без шапки — stale\n",
        "dead_path.md": ("---\nname: dead_path\ndescription: мёртвый путь\nmetadata:\n"
                         "  type: user\n---\n\nПуть: ~/no-such-dir-199/x.md\n"),
        "p1.md": pref("p1", "первое предпочтение"),
        "p2.md": pref("p2", "второе предпочтение"),
        "p3.md": pref("p3", "третье предпочтение"),
    })
    r = run("apply", "--dir", str(mem), "--max-lines", "3")
    assert r.returncode == 0, r.stderr
    targets = link_targets(mem)
    assert len(targets) <= 3, f"строк-ссылок больше предела: {targets}"
    missing = [t for t in targets if not (mem / t).is_file()]
    assert missing == [], f"индекс ссылается на отсутствующие файлы: {missing}"
    assert targets == ["INDEX_topic.md", "dead_path.md", "p1.md"], \
        "маршрут занимает место первым: 1 маршрут + 2 записи = предел 3; " \
        "запись с мёртвым путём — обычное предпочтение"
    for over in ("p2.md", "p3.md"):
        assert not (mem / over).exists(), f"{over} сверх предела остался в живой папке"
    assert not (mem / "no_header.md").exists(), "no_header.md не ушёл в архив"


def test_apply_drops_absolute_and_dotted_links_to_archived(tmp_path):
    """Задача #199, круг 3: ссылка на архивируемый файл в абсолютной форме
    (<папка>/stale.md) или с ./ не остаётся в индексе: цель сравнивается
    по нормализованному пути относительно папки, строка, чья цель после apply
    не существует, снимается (dangling = 0)."""
    mem = tmp_path / "memory"
    mem.mkdir()
    abs_link = str(mem / "stale.md")
    (mem / "MEMORY.md").write_text(
        "# Memory Index\n\n"
        "- [Живой маршрут](INDEX_topic.md)\n"
        f"- [Абсолютная]({abs_link})\n"
        "- [Точечная](./stale.md)\n"
        "- [Первое](p1.md)\n",
        encoding="utf-8",
    )
    (mem / "INDEX_topic.md").write_text("# Тематический индекс\n", encoding="utf-8")
    (mem / "stale.md").write_text("текст без шапки — stale\n", encoding="utf-8")
    (mem / "p1.md").write_text(pref("p1", "первое предпочтение"), encoding="utf-8")
    r = run("apply", "--dir", str(mem), "--max-lines", "10")
    assert r.returncode == 0, r.stderr
    targets = link_targets(mem)
    assert set(targets) == {"INDEX_topic.md", "p1.md"}, \
        f"в индексе остались ссылки на архивируемый файл: {targets}"
    assert all((mem / t).is_file() for t in targets), \
        "в индексе висячая ссылка (dangling != 0)"
    assert not (mem / "stale.md").exists(), "stale-файл не ушёл в архив"


def test_apply_routes_over_limit_keep_first_and_warn(tmp_path):
    """Маршрутов больше предела: остаются первые max_lines, записи в индекс не
    попадают (уходят в архив), в сводке — предупреждение."""
    mem = build_folder(tmp_path, {
        "MEMORY.md": ("# Memory Index\n- [Индекс A](INDEX_a.md)\n"
                      "- [Индекс B](INDEX_b.md)\n- [Индекс C](INDEX_c.md)\n"
                      "- [Первое](p1.md)\n- [Второе](p2.md)\n"),
        "INDEX_a.md": "# A\n", "INDEX_b.md": "# B\n", "INDEX_c.md": "# C\n",
        "p1.md": pref("p1", "первое предпочтение"),
        "p2.md": pref("p2", "второе предпочтение"),
    })
    r = run("apply", "--dir", str(mem), "--max-lines", "2")
    assert r.returncode == 0, r.stderr
    assert link_targets(mem) == ["INDEX_a.md", "INDEX_b.md"]
    assert "маршрут" in r.stdout and "Внимание" in r.stdout, \
        "превышение предела маршрутами не отмечено в сводке"
    assert not (mem / "p1.md").exists() and not (mem / "p2.md").exists(), \
        "записи сверх предела остались в живой папке"
    assert (mem / "INDEX_c.md").exists(), "тематический индекс — не запись, не архивируется"


def test_apply_subfolder_record_gets_resolvable_link(tmp_path):
    """Строка индекса, ссылающаяся на запись из подпапки только по имени файла,
    ведёт в никуда: после apply такая запись получает строку с реальным путём."""
    mem = build_folder(tmp_path, {
        "MEMORY.md": "# Memory Index\n- [Первое](p1.md)\n",
        "sub/p1.md": pref("p1", "первое предпочтение"),
    })
    r = run("apply", "--dir", str(mem), "--max-lines", "5")
    assert r.returncode == 0, r.stderr
    assert link_targets(mem) == ["sub/p1.md"]


def test_apply_enriches_metadata_without_overwrite(memory):
    before_verified = (memory / "project_verified_fact.md").read_bytes()
    r = run("apply", "--dir", str(memory), home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    after_verified = (memory / "project_verified_fact.md").read_bytes()
    assert before_verified == after_verified, "существующие metadata перезаписаны"
    enriched = (memory / "project_hypothesis_fact.md").read_text(encoding="utf-8")
    assert "  status: hypothesis" in enriched
    assert any(ln.strip() == "checked:" for ln in enriched.splitlines())


def test_restore_returns_original_bytes(memory):
    before = snapshot(memory)
    r = run("apply", "--dir", str(memory), "--max-lines", "4",
            home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    label = sorted((memory / ".archive").iterdir())[0].name
    r2 = run("restore", "--dir", str(memory), label,
             home=memory.parent / "home")
    assert r2.returncode == 0, r2.stderr
    assert snapshot(memory) == before, "restore не вернул исходное побайтово"


def test_apply_is_idempotent(memory):
    run("apply", "--dir", str(memory), home=memory.parent / "home")
    after_first = snapshot(memory)
    r = run("apply", "--dir", str(memory), home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    assert snapshot(memory) == after_first, "повторный apply изменил живую папку"


def test_apply_refuses_without_snapshot(memory):
    (memory / ".archive").write_text("не каталог\n", encoding="utf-8")
    before = snapshot(memory)
    r = run("apply", "--dir", str(memory), home=memory.parent / "home")
    assert r.returncode != 0
    assert snapshot(memory) == before, "apply без снимка всё же менял файлы"
    assert "снимок" in (r.stderr + r.stdout).lower()


def test_apply_refuses_real_claude_memory(tmp_path):
    fake_real = tmp_path / ".claude" / "projects" / "x" / "memory"
    fake_real.mkdir(parents=True)
    (fake_real / "MEMORY.md").write_text("# t\n", encoding="utf-8")
    r = run("apply", "--dir", str(fake_real))
    assert r.returncode != 0
    assert (fake_real / "MEMORY.md").read_bytes() == b"# t\n"
    assert not (fake_real / ".archive").exists()
    r2 = run("restore", "--dir", str(fake_real), "anylabel")
    assert r2.returncode != 0


def test_apply_flag_unlocks_claude_like_path(tmp_path):
    fake_real = tmp_path / ".claude" / "projects" / "x" / "memory"
    shutil.copytree(FIXTURE, fake_real)
    (tmp_path / "home" / "exists").mkdir(parents=True)
    (tmp_path / "home" / "exists" / "notes.md").write_text("a\n")
    r = run("apply", "--dir", str(fake_real), "--allow-claude-projects",
            home=tmp_path / "home")
    assert r.returncode == 0, r.stderr


def test_restore_unknown_label_fails(memory):
    run("apply", "--dir", str(memory), home=memory.parent / "home")
    r = run("restore", "--dir", str(memory), "no-such-label",
            home=memory.parent / "home")
    assert r.returncode != 0


def test_restore_rejects_traversal_label(memory):
    r = run("restore", "--dir", str(memory), "../..",
            home=memory.parent / "home")
    assert r.returncode != 0


def test_restore_keeps_edit_made_after_apply(memory):
    """Codex PR #627: restore must not silently overwrite what changed after apply."""
    r = run("apply", "--dir", str(memory), home=memory.parent / "home")
    assert r.returncode == 0, r.stderr
    label = sorted((memory / ".archive").iterdir())[0].name
    index = memory / "MEMORY.md"
    edited = index.read_bytes() + b"- [New note](new_note.md) \xe2\x80\x94 after apply\n"
    index.write_bytes(edited)
    r2 = run("restore", "--dir", str(memory), label, home=memory.parent / "home")
    assert r2.returncode == 0, r2.stderr
    kept = [p for p in (memory / ".archive").glob("*/MEMORY.md") if p.read_bytes() == edited]
    assert kept, "правка после apply потеряна при restore"
    assert kept[0].parent.name != label


def test_restore_refuses_damaged_snapshot(memory):
    """Снимок испорчен после apply (файл или MANIFEST.json): restore отказывает до
    первой записи, живая папка не меняется."""
    run("apply", "--dir", str(memory), "--max-lines", "4",
        home=memory.parent / "home")
    label = sorted((memory / ".archive").iterdir())[0].name
    snap_dir = memory / ".archive" / label
    victim = snap_dir / "feedback_extra_02.md"  # после apply есть только в снимке
    victim.write_bytes(victim.read_bytes() + b"spoiled")
    before = snapshot(memory)
    r = run("restore", "--dir", str(memory), label, home=memory.parent / "home")
    assert r.returncode != 0
    assert "повреждён" in r.stderr
    assert snapshot(memory) == before, "restore с испорченным снимком писал в папку"
    assert not (memory / "feedback_extra_02.md").exists()

    manifest = snap_dir / "MANIFEST.json"
    good = manifest.read_bytes()
    for junk in ("{не json", "{}", "[]"):
        manifest.write_text(junk, encoding="utf-8")
        r = run("restore", "--dir", str(memory), label,
                 home=memory.parent / "home")
        assert r.returncode != 0, f"restore принял манифест {junk!r}"
        assert "Отказ" in r.stderr
        assert snapshot(memory) == before
    manifest.write_bytes(good)
    r = run("restore", "--dir", str(memory), label, home=memory.parent / "home")
    assert r.returncode != 0, "restore не заметил испорченный файл снимка"


# --------------------------------------------- apply: правило #199 в metadata


def test_apply_marks_indexed_preference_verified(tmp_path):
    """п.1, правило #199: предпочтение, на которое ссылался MEMORY.md до apply,
    получает verified/in-index и дату apply; предпочтение вне индекса —
    hypothesis с пустым checked, без status_basis."""
    mem = build_folder(tmp_path, {
        "MEMORY.md": "# Memory Index\n- [Первое](p1.md)\n",
        "p1.md": pref("p1", "первое предпочтение"),
        "p2.md": pref("p2", "второе предпочтение вне индекса"),
    })
    d1 = date.today()
    r = run("apply", "--dir", str(mem))
    d2 = date.today()
    assert r.returncode == 0, r.stderr
    p1 = (mem / "p1.md").read_text(encoding="utf-8")
    assert re.search(r"^  status: verified$", p1, re.M)
    assert re.search(r"^  status_basis: in-index$", p1, re.M)
    assert checked_date(p1) in {d1.isoformat(), d2.isoformat()}, p1
    p2 = (mem / "p2.md").read_text(encoding="utf-8")
    assert re.search(r"^  status: hypothesis$", p2, re.M), "вне индекса — не verified"
    assert "status_basis" not in p2
    assert re.search(r"^  checked:\s*$", p2, re.M)


def test_apply_fact_in_index_stays_hypothesis(tmp_path):
    """Факт, стоящий в индексе, не становится verified: правило #199 —
    только про preference (user/feedback)."""
    mem = build_folder(tmp_path, {
        "MEMORY.md": "# Memory Index\n- [Факт](f1.md)\n",
        "f1.md": ("---\nname: f1\ndescription: факт в индексе\nmetadata:\n"
                  "  type: project\n---\n\nтело\n"),
    })
    r = run("apply", "--dir", str(mem))
    assert r.returncode == 0, r.stderr
    f1 = (mem / "f1.md").read_text(encoding="utf-8")
    assert re.search(r"^  status: hypothesis$", f1, re.M)
    assert "status_basis" not in f1
    assert re.search(r"^  checked:\s*$", f1, re.M)


def test_apply_broken_index_link_not_verified(tmp_path):
    """Битая ссылка old/x.md в индексе не делает запись x.md в корне verified
    (та же сверка, что memmigrate.indexed_relpaths)."""
    mem = build_folder(tmp_path, {
        "MEMORY.md": "# Memory Index\n- [Битая](old/p1.md)\n",
        "p1.md": pref("p1", "первое предпочтение"),
    })
    r = run("apply", "--dir", str(mem))
    assert r.returncode == 0, r.stderr
    p1 = (mem / "p1.md").read_text(encoding="utf-8")
    assert re.search(r"^  status: hypothesis$", p1, re.M)
    assert "status_basis" not in p1


def test_apply_keeps_existing_hypothesis_status(tmp_path):
    """Уже стоящий статус не трогается, даже у записи из индекса."""
    mem = build_folder(tmp_path, {
        "MEMORY.md": "# Memory Index\n- [Первое](p1.md)\n",
        "p1.md": pref_fm("p1", "уже с гипотезой", status="hypothesis", checked=""),
    })
    before = (mem / "p1.md").read_bytes()
    r = run("apply", "--dir", str(mem))
    assert r.returncode == 0, r.stderr
    assert (mem / "p1.md").read_bytes() == before, \
        "apply перезаписал уже стоящий статус"


# --------------------------------------------------------------- fix-status


def fix_status_files():
    """Папка «после уборки»: разные пригодность записей к исправлению."""
    return {
        "MEMORY.md": ("# Memory Index\n- [Гипотеза](p_hyp.md)\n"
                      "- [С датой](p_checked.md)\n- [Уже verified](p_done.md)\n"
                      "- [Факт](f1.md)\n"),
        "p_hyp.md": pref_fm("p_hyp", "гипотеза из индекса",
                            status="hypothesis", checked=""),
        "p_checked.md": pref_fm("p_checked", "с датой проверки",
                                status="hypothesis", checked="2026-01-01"),
        "p_done.md": pref_fm("p_done", "уже проверено",
                             status="verified", checked="2026-02-02"),
        "f1.md": ("---\nname: f1\ndescription: факт\nmetadata:\n"
                  "  type: project\n---\n\nтело\n"),
        "p_out.md": pref_fm("p_out", "вне индекса", status="hypothesis", checked=""),
    }


def test_fix_status_fixes_only_suitable(tmp_path):
    """п.2: исправляется только preference с hypothesis и пустым checked,
    на которую ссылается текущий MEMORY.md; остальные — байт в байт."""
    mem = build_folder(tmp_path, fix_status_files())
    untouched = {rp: (mem / rp).read_bytes() for rp in
                 ("p_checked.md", "p_done.md", "f1.md", "p_out.md", "MEMORY.md")}
    d1 = date.today()
    r = run("fix-status", "--dir", str(mem))
    d2 = date.today()
    assert r.returncode == 0, r.stderr
    assert "Исправлено записей: 1" in r.stdout
    assert "p_hyp.md" in r.stdout
    assert "p_checked.md" not in r.stdout and "p_out.md" not in r.stdout
    hyp = (mem / "p_hyp.md").read_text(encoding="utf-8")
    assert re.search(r"^  status: verified$", hyp, re.M)
    assert re.search(r"^  status_basis: in-index$", hyp, re.M)
    assert checked_date(hyp) in {d1.isoformat(), d2.isoformat()}, hyp
    for rp, data in untouched.items():
        assert (mem / rp).read_bytes() == data, f"{rp} изменён зря"


def test_fix_status_snapshot_and_restore(tmp_path):
    """Перед правкой — снимок .archive/<метка>-fix-status; restore возвращает
    папку побайтово."""
    mem = build_folder(tmp_path, fix_status_files())
    before = snapshot(mem)
    r = run("fix-status", "--dir", str(mem))
    assert r.returncode == 0, r.stderr
    labels = sorted(p.name for p in (mem / ".archive").iterdir())
    assert len(labels) == 1 and labels[0].endswith("-fix-status"), labels
    assert (mem / ".archive" / labels[0] / "MANIFEST.json").is_file()
    assert snapshot(mem) != before, "fix-status ничего не исправил"
    r2 = run("restore", "--dir", str(mem), labels[0])
    assert r2.returncode == 0, r2.stderr
    assert snapshot(mem) == before, "restore не вернул папку побайтово"


def test_fix_status_dry_run_writes_nothing(tmp_path):
    mem = build_folder(tmp_path, fix_status_files())
    before = snapshot(mem)
    r = run("fix-status", "--dir", str(mem), "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "p_hyp.md" in r.stdout
    assert snapshot(mem) == before, "dry-run менял файлы"
    assert not (mem / ".archive").exists(), "dry-run делал снимок"


def test_fix_status_refuses_claude_projects(tmp_path):
    fake = tmp_path / ".claude" / "projects" / "x" / "memory"
    fake.mkdir(parents=True)
    (fake / "MEMORY.md").write_text("# t\n- [Гипотеза](p_hyp.md)\n", encoding="utf-8")
    (fake / "p_hyp.md").write_text(
        pref_fm("p_hyp", "гипотеза", status="hypothesis", checked=""), encoding="utf-8")
    before = (fake / "p_hyp.md").read_bytes()
    r = run("fix-status", "--dir", str(fake))
    assert r.returncode != 0
    assert (fake / "p_hyp.md").read_bytes() == before, "отказ всё же писал в папку"
    assert not (fake / ".archive").exists()
    r2 = run("fix-status", "--dir", str(fake), "--allow-claude-projects")
    assert r2.returncode == 0, r2.stderr
    assert re.search(r"^  status: verified$",
                     (fake / "p_hyp.md").read_text(encoding="utf-8"), re.M)


def test_fix_status_ignores_broken_link(tmp_path):
    """Битая ссылка в текущем индексе не делает запись подходящей; без правок
    ни снимка, ни записей."""
    mem = build_folder(tmp_path, {
        "MEMORY.md": "# Memory Index\n- [Битая](old/p1.md)\n",
        "p1.md": pref_fm("p1", "в корне", status="hypothesis", checked=""),
    })
    r = run("fix-status", "--dir", str(mem))
    assert r.returncode == 0, r.stderr
    assert "Исправлено записей: 0" in r.stdout
    assert re.search(r"^  status: hypothesis$",
                     (mem / "p1.md").read_text(encoding="utf-8"), re.M)
    assert not (mem / ".archive").exists(), "снимок без правок не нужен"


def test_fix_status_adds_missing_checked_line(tmp_path):
    """Строки checked в шапке не было вовсе — проверенная дата дописывается."""
    mem = build_folder(tmp_path, {
        "MEMORY.md": "# Memory Index\n- [Гипотеза](p_hyp.md)\n",
        "p_hyp.md": ("---\nname: p_hyp\ndescription: без строки checked\nmetadata:\n"
                     "  type: user\n  status: hypothesis\n---\n\nтело\n"),
    })
    r = run("fix-status", "--dir", str(mem))
    assert r.returncode == 0, r.stderr
    hyp = (mem / "p_hyp.md").read_text(encoding="utf-8")
    assert re.search(r"^  status: verified$", hyp, re.M)
    assert re.search(rf"^  checked: {date.today().isoformat()}$", hyp, re.M)


def test_fix_status_write_failure_keeps_live_file_whole(tmp_path):
    """Находка Codex на #649: сбой записи после снимка не должен оставлять живую запись
    усечённой. Сбой имитируется независимо от способа записи: любая запись в файл папки
    вне .archive пишет начало текста и падает OSError (как «нет места»)."""
    mem = build_folder(tmp_path, fix_status_files())
    before = (mem / "p_hyp.md").read_bytes()
    code = (
        "import builtins, io, os, sys\n"
        f"MEM = {str(mem)!r}\n"
        "real_open = io.open\n"
        "class Half:\n"
        "    def __init__(self, fh): self.fh = fh\n"
        "    def write(self, text):\n"
        "        self.fh.write(text[:10]); self.fh.flush()\n"
        "        raise OSError(28, 'нет места')\n"
        "    def __getattr__(self, name): return getattr(self.fh, name)\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): self.fh.close()\n"
        "def fake_open(file, mode='r', *args, **kwargs):\n"
        "    fh = real_open(file, mode, *args, **kwargs)\n"
        "    path = os.path.abspath(os.fspath(file)) if not isinstance(file, int) else ''\n"
        "    if 'w' in mode and path.startswith(MEM + os.sep) and '/.archive/' not in path:\n"
        "        return Half(fh)\n"
        "    return fh\n"
        "io.open = builtins.open = fake_open\n"
        f"sys.path.insert(0, {str(MEMCLEAN.parent)!r})\n"
        "import memclean\n"
        f"sys.exit(memclean.main(['fix-status', '--dir', MEM]))\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "нет места" in r.stdout + r.stderr, "сработал не внедрённый сбой записи: " + r.stdout + r.stderr
    assert (mem / "p_hyp.md").read_bytes() == before, "живая запись испорчена сбоем записи"
    assert not [p.name for p in mem.iterdir() if ".tmp-" in p.name], "остался временный файл"


def test_indexed_relpaths_tilde_name_without_slash_is_plain_file(tmp_path):
    """Ревью #843: ~draft.md — имя файла, а не домашний каталог пользователя draft.md."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "memclean_tilde", Path(__file__).resolve().parents[1] / "memclean.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    folder = tmp_path / "mem"
    folder.mkdir()
    (folder / "~draft.md").write_text("x\n", encoding="utf-8")
    (folder / "MEMORY.md").write_text("- [Черновик](~draft.md) — заметка\n", encoding="utf-8")
    assert mod.indexed_relpaths(folder) == {"~draft.md"}


def _load_memclean(name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parents[1] / "memclean.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_link_relpath_dir_symlink_alias_is_same_record(tmp_path):
    """#639: ссылка alias/x.md через симлинк-каталог на эту же папку — запись x.md."""
    mod = _load_memclean("memclean_alias")
    folder = tmp_path / "mem"
    folder.mkdir()
    (folder / "x.md").write_text("x\n", encoding="utf-8")
    (folder / "alias").symlink_to(folder, target_is_directory=True)
    outside = tmp_path / "out"
    outside.mkdir()
    (folder / "away").symlink_to(outside, target_is_directory=True)
    assert mod.link_relpath(folder, "alias/x.md") == "x.md"
    assert mod.link_relpath(folder, "./sub/../x.md") == "x.md"
    # «..» после симлинка — по настоящему каталогу: alias/.. — родитель папки
    assert mod.link_relpath(folder, "alias/../x.md") is None
    assert mod.link_relpath(folder, "x.md") == "x.md"
    assert mod.link_relpath(folder, "sub/y.md") == "sub/y.md"  # нет каталога — путь как есть
    assert mod.link_relpath(folder, "away/z.md") is None       # симлинк ведёт вне папки
    assert mod.link_relpath(folder, "../x.md") is None


def test_link_relpath_tilde_not_before_slash_is_plain_path(tmp_path):
    """#639: ~ раскрывается только перед / — ~draft.md и ~nouser/x.md обычные
    пути (expanduser на них падает: нет такого пользователя)."""
    mod = _load_memclean("memclean_tilde_link")
    folder = tmp_path / "mem"
    folder.mkdir()
    (folder / "~draft.md").write_text("x\n", encoding="utf-8")
    outside = tmp_path / "out"
    outside.mkdir()
    (folder / "~away").symlink_to(outside, target_is_directory=True)
    assert mod.link_relpath(folder, "~draft.md") == "~draft.md"
    assert mod.link_relpath(folder, "~nouser/x.md") == "~nouser/x.md"  # нет каталога — путь как есть
    assert mod.link_relpath(folder, "~away/x.md") is None             # симлинк ведёт вне папки
    # то же правило в path_exists (токен-цель не начинается с ~/): без падения
    assert mod.path_exists(str(folder / "~draft.md")) is True
    assert mod.path_exists("~nouser/x.md") is False


def test_rebuild_index_tilde_named_target_outside_is_route(tmp_path):
    """#639: ветка «цель вне папки» не зовёт expanduser на цель вида ~away/x.md."""
    mod = _load_memclean("memclean_tilde_rebuild")
    folder = tmp_path / "mem"
    folder.mkdir()
    outside = tmp_path / "out"
    outside.mkdir()
    (outside / "x.md").write_text("x\n", encoding="utf-8")
    (folder / "~away").symlink_to(outside, target_is_directory=True)
    (folder / "MEMORY.md").write_text("- [X](~away/x.md) — маршрут\n", encoding="utf-8")
    res = mod.rebuild_index(folder, [], [], 10)
    assert res["routes"] == 1
    assert "~away/x.md" in (folder / "MEMORY.md").read_text(encoding="utf-8")


def test_apply_survives_tilde_named_targets(tmp_path, monkeypatch):
    """#639: ~draft.md — обычное имя файла. Существует — строка остаётся записью;
    ~gone.md и ~nouser/x.md без файла — строки снимаются без падения;
    ~/… внутри папки — та же запись, а не маршрут."""
    monkeypatch.setenv("HOME", str(tmp_path))
    mem = build_folder(tmp_path, {
        "MEMORY.md": ("# Memory Index\n"
                      "- [Черновик](~draft.md)\n"
                      "- [Нет файла](~gone.md)\n"
                      "- [Чужой пользователь](~nouser/x.md)\n"
                      "- [Тильда](~/memory/p1.md)\n"),
        "~draft.md": pref("draft", "черновое имя с тильдой"),
        "p1.md": pref("p1", "первое предпочтение"),
    })
    r = run("apply", "--dir", str(mem), "--max-lines", "10")
    assert r.returncode == 0, r.stderr
    assert link_targets(mem) == ["~draft.md", "~/memory/p1.md"]
    for rp in ("~draft.md", "p1.md"):
        assert re.search(r"^  status: verified$",
                         (mem / rp).read_text(encoding="utf-8"), re.M), \
            f"{rp} в индексе — то же основание verified/in-index, что обычной записи"


def test_rebuild_index_alias_line_is_not_a_route(tmp_path):
    """#639: строка alias/x.md не остаётся маршрутом к записи, которую apply убирает."""
    mod = _load_memclean("memclean_alias_rebuild")
    folder = tmp_path / "mem"
    folder.mkdir()
    (folder / "x.md").write_text("x\n", encoding="utf-8")
    (folder / "alias").symlink_to(folder, target_is_directory=True)
    (folder / "MEMORY.md").write_text("- [X](alias/x.md) — запись\n", encoding="utf-8")
    res = mod.rebuild_index(folder, [], [], 10, archiving=frozenset({"x.md"}))
    assert res["routes"] == 0
    assert "alias/x.md" not in (folder / "MEMORY.md").read_text(encoding="utf-8")


def test_restore_does_not_drop_file_changed_after_it_was_kept(tmp_path, monkeypatch):
    """#639: файл, созданный после снимка и изменённый уже после сохранения рядом,
    restore не удаляет: новое содержимое остаётся, сверка сообщает расхождение."""
    mod = _load_memclean("memclean_race")
    folder = tmp_path / "mem"
    folder.mkdir()
    (folder / "a.md").write_text("a\n", encoding="utf-8")
    label_dir = folder / ".archive" / "L"
    mod.write_snapshot(folder, label_dir)
    (folder / "new.md").write_text("v1\n", encoding="utf-8")
    real_copy = shutil.copy2

    def racing_copy(src, dst, *a, **kw):
        out = real_copy(src, dst, *a, **kw)
        # копия рядом уже сверена, идёт возврат файлов снимка: пишет другой писатель
        if Path(src).parent == label_dir and Path(dst).name == "a.md":
            (folder / "new.md").write_text("v2\n", encoding="utf-8")
        return out

    monkeypatch.setattr(mod.shutil, "copy2", racing_copy)
    res = mod.restore_folder(folder, "L")
    assert (folder / "new.md").read_text(encoding="utf-8") == "v2\n"
    assert res["verified"] is False and "new.md" in res["verify_error"]
    kept = list((folder / ".archive").glob("L-pre-restore-*/new.md"))
    assert kept and kept[0].read_text(encoding="utf-8") == "v1\n"


def test_restore_still_removes_created_file_without_race(tmp_path):
    """Контроль к тесту выше: без гонки созданный файл снимается, сверка сходится."""
    mod = _load_memclean("memclean_norace")
    folder = tmp_path / "mem"
    folder.mkdir()
    (folder / "a.md").write_text("a\n", encoding="utf-8")
    mod.write_snapshot(folder, folder / ".archive" / "L")
    (folder / "new.md").write_text("v1\n", encoding="utf-8")
    (folder / "a.md").write_text("changed\n", encoding="utf-8")
    res = mod.restore_folder(folder, "L")
    assert not (folder / "new.md").exists()
    assert (folder / "a.md").read_text(encoding="utf-8") == "a\n"
    assert res["verified"] is True


def test_apply_alias_line_to_kept_preference_is_entry(tmp_path):
    """Ревью #850: строка alias/p1.md на сохраняемое предпочтение остаётся записью
    индекса (не маршрут, без второй строки p1.md) и даёт p1 verified/in-index."""
    mem = build_folder(tmp_path, {
        "MEMORY.md": "# Memory Index\n- [Первое](alias/p1.md)\n",
        "p1.md": pref("p1", "первое предпочтение"),
    })
    (mem / "alias").symlink_to(mem, target_is_directory=True)
    r = run("apply", "--dir", str(mem))
    assert r.returncode == 0, r.stderr
    index = (mem / "MEMORY.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\(([^)]+)\)", index)
    assert links == ["alias/p1.md"], index
    assert re.search(r"^  status: verified$", (mem / "p1.md").read_text(encoding="utf-8"), re.M)


def test_restore_cli_exits_1_when_folder_does_not_match(tmp_path, monkeypatch, capsys):
    """Ревью #850: расхождение после restore — код 1, а не 0 с одним stderr."""
    mod = _load_memclean("memclean_cli_exit")
    folder = tmp_path / "mem"
    folder.mkdir()
    monkeypatch.setattr(mod, "restore_folder", lambda *a, **k: {
        "files": 1, "kept_dir": None, "kept_files": 0,
        "verified": False, "verify_error": "остались не из снимка: new.md"})
    with pytest.raises(SystemExit) as exc:
        mod.main(["restore", "--dir", str(folder), "L"])
    assert exc.value.code == 1
    assert "new.md" in capsys.readouterr().err
    monkeypatch.setattr(mod, "restore_folder", lambda *a, **k: {
        "files": 1, "kept_dir": None, "kept_files": 0,
        "verified": True, "verify_error": None})
    mod.main(["restore", "--dir", str(folder), "L"])  # совпало — без выхода с ошибкой
