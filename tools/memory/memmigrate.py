#!/usr/bin/env python3
"""memmigrate — перенос локальной памяти Claude в gbrain (ADR 0002: локально только
предпочтения из индекса — предел --max-lines, по умолчанию 60 строк; факты
и прочие уроки — в gbrain).

Локальная память живёт в ~/.claude/projects/<проект>/memory/. Уборщик
(memclean.py) оставляет предпочтения, помечает факты и архивирует stale.
Этот инструмент переносит в gbrain факты (project/reference) и всё, что не осталось
в индексе после memclean (включая вытесненное за предел — из снимка),
страницами (verified — только предпочтения, стоявшие в индексе MEMORY.md до переноса;
прочие предпочтения и факты — hypothesis), а файлы записей переносит в архив
<папка>/.archive/<метка>-migrated/ — ничего не удаляет.

Подкоманды:
  plan --dir ПАПКА --project P [--json]
      только чтение: раскладка через memclean — preference остаётся в индексе до 60
      строк, прочие preference уходят в gbrain,
      fact уходит в gbrain (показан будущий slug), stale и копии индекса
      уходят в архив, unknown остаётся. Счётчики и до 5 примеров на группу
      (имя и description).
  apply --dir ПАПКА --project P --allow-claude-projects [--max-lines N]
         [--put-cmd CMD]
      1) до любых изменений папки: разные записи не должны давать один slug
         (Note.md и note.md, то же имя файла в подпапке) — иначе отказ с
         перечнем, папка не тронута.
      2) memclean apply этой папки: снимок, архивация stale, пересборка
         индекса (предел строк — --max-lines N, целое ≥ 1, по умолчанию
         как у memclean — 60; N < 1 или не число — отказ до любых
         изменений папки). Снимка нет — отказ, дальше ничего.
      3) каждая запись, не оставшаяся в индексе (факты, уроки вне индекса,
         вытесненные за предел — из снимка): страница во временном файле с
         шапкой slug: memory/<P>/<stem> (в нижнем регистре), title из name,
         description из description записи (одной строкой, если есть),
         type: memory, status: verified для предпочтения (user/feedback), которое
         стояло в индексе MEMORY.md до переноса, иначе hypothesis; status_basis:
         in-index | preference-outside-index | fact; checked из metadata.checked (у предпочтения —
         иначе дата правки, иначе день переноса), source: claude-local-memory, project: <P>; тело — тело
         записи. Запись командой put-команды; по умолчанию это
         python3 <корень>/Dev/gbrain-context/scripts/gbrain_put.py, где
         корень — AGENTS_HOME или домашний каталог; --put-cmd подменяет её
         (используется в тестах). Успех — только код 0: скрипт сам читает
         страницу обратно.
      4) при успехе файл записи переносится в .archive/<метка>-migrated/
         (не удаляется), его строка снимается с MEMORY.md. После первого
         отказа записи остальные записи папки не пишутся.
      5) «всё или откат»: если хоть одна запись не перенесена (отказ put или
         сбой после записи), папка возвращается к снимку memclean — тот же
         код, что memclean restore, который ещё и снимает созданное apply
         (например MEMORY.md, когда индекса не было) и сверяет живую папку
         (вне .archive) со снимком побайтно; итоговый код ненулевой, в сводке
         «откат: папка возвращена к снимку <метка>». Откат возвращает файлы,
         но не страницы gbrain: записанные до отказа страницы остаются в
         gbrain до ручной уборки (slugs в отчёте).
      6) отчёт REPORT.json в .archive/<метка>-migrated/: slugs перенесённых
         страниц (после отката — список для ручной уборки в gbrain),
         не перенесённые (rc и первая строка stderr), метка снимка memclean,
         итог отката.
  apply-all --root R --allow-claude-projects [--max-lines N]
         [--put-cmd CMD]
      то же по каждому R/*/memory с записями. Папки, в пути которых есть
      claude-tmp или scratchpad, и пустые пропускаются (пропуск виден в
      сводке). Имя проекта — из имени папки: префикс -var-lib-orca-Dev-
      снят, ведущие - убраны (-var-lib-orca-Dev--shopware-repository →
      shopware-repository). Итог — одна сводка на все папки; отказ в одной
      папке (сорванный снимок, совпадение slug) не мешает остальным, но даёт
      ненулевой итоговый код.

Флаг --allow-claude-projects обязателен для apply и apply-all по любой
папке — защита от случайного запуска по настоящей памяти
~/.claude/projects (ту же проверку повторяет memclean.apply).

Откат локальных файлов: memclean.py restore --dir <папка> <метка из
отчёта> возвращает папку к состоянию снимка. Страницы в gbrain этим
инструментом не удаляются и не перезаписываются при откате — их slugs
перечислены в REPORT.json.

Границы честности:
- какие записи уйдут в gbrain, решается после memclean apply: stale не
  переносится (остаётся только в снимке), вытесненные за предел индекса
  переносятся из снимка;
- успех записи подтверждает только код 0 put-команды; вывод команды не
  разбирается;
- эвристика дублей наследуется от memclean (см. её докстринг), ложные
  срабатывания лечатся restore по метке снимка; мёртвый путь запись не
  останавливает — она переносится как обычно.
"""
import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import memclean  # noqa: E402

PUT_TIMEOUT_S = 120   # сек: дочерняя put-команда не должна висеть вечно
PLAN_EXAMPLES = 5     # примеров на группу в plan
DEV_PREFIX = "-var-lib-orca-Dev-"


# --------------------------------------------------------------- страница

def stem_of(basename: str) -> str:
    return basename[:-3] if basename.endswith(".md") else basename


def make_slug(project: str, basename: str) -> str:
    return f"memory/{project}/{stem_of(basename)}".lower()


def record_body(rec) -> str:
    """Текст записи после закрывающего --- (или весь текст, если шапки нет)."""
    lines = (rec.text or "").split("\n")
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return "\n".join(lines[i + 1:]).strip("\n") + "\n"
    return (rec.text or "").strip("\n") + "\n"


def page_status(rec, today: str, was_indexed: bool = False) -> tuple[str, str, str]:
    """(status, checked, status_basis).

    verified — только предпочтение (user/feedback), которое стояло в индексе MEMORY.md
    до переноса: его и так грузила каждая сессия, статус «проверено» ничего нового в
    стартовую загрузку не добавляет (status_basis: in-index). Предпочтение вне индекса —
    запись агента без подтверждения владельцем — hypothesis (status_basis:
    preference-outside-index): поднять такие одним фильтром можно позже. Проектный
    факт — hypothesis (status_basis: fact). Дата проверки у предпочтения —
    metadata.checked, иначе дата правки, иначе день переноса; у факта — как была."""
    if rec.category == "preference":
        modified = str(rec.meta.get("modified") or "")[:10]
        checked_on = rec.checked or modified or today
        if was_indexed:
            return "verified", checked_on, "in-index"
        return "hypothesis", checked_on, "preference-outside-index"
    return "hypothesis", rec.checked or "", "fact"


def one_line(text) -> str:
    return " ".join(str(text or "").split())


def build_page(rec, project: str, slug: str, today: str | None = None,
               was_indexed: bool = False) -> str:
    title = rec.name or stem_of(rec.basename)
    status, checked_on, basis = page_status(rec, today or date.today().isoformat(),
                                            was_indexed)
    checked = f"checked: {checked_on}" if checked_on else "checked:"
    lines = [
        f"slug: {slug}",
        f"title: {yaml_scalar(title)}",
    ]
    if one_line(rec.desc):
        lines.append(f"description: {yaml_scalar(rec.desc)}")
    header = "\n".join(lines + [
        "type: memory",
        f"status: {status}",
        f"status_basis: {basis}",
        checked,
        "source: claude-local-memory",
        f"project: {project}",
    ])
    return "---\n" + header + "\n---\n\n" + record_body(rec)


# --------------------------------------------------------------- put-команда

def default_put_cmd() -> str:
    root = os.environ.get("AGENTS_HOME") or str(Path.home())
    script = Path(root) / "Dev" / "gbrain-context" / "scripts" / "gbrain_put.py"
    return "python3 " + shlex.quote(str(script))


def run_put(cmd: str, page_path: Path):
    """(rc, первая строка stderr). rc None — команда не запустилась или
    превысила таймаут; rc 0 — единственный признак успеха."""
    argv = shlex.split(cmd) + [str(page_path)]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=PUT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None, f"put-команда превысила таймаут {PUT_TIMEOUT_S}с"
    except OSError as exc:
        return None, f"put-команда не запущена: {exc}"
    err_lines = (proc.stderr or "").strip().splitlines()
    return proc.returncode, (err_lines[0] if err_lines else "")


def put_page(cmd: str, content: str):
    """Страница во временном файле уходит put-команде; файл удаляется всегда."""
    fd, name = tempfile.mkstemp(suffix=".md", prefix="memmigrate-")
    path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except OSError:
        path.unlink(missing_ok=True)
        raise
    try:
        return run_put(cmd, path)
    finally:
        path.unlink(missing_ok=True)


# --------------------------------------------------------------- перенос файла

def _entry_targets(line: str, basename: str) -> bool:
    m = memclean.ENTRY_RE.match(line)
    if not m:
        return False
    target = m.group("target")
    return target == basename or target.endswith("/" + basename)


def remove_index_lines(memdir: Path, basename: str) -> int:
    """Снять из MEMORY.md строки-записи на файл. Возвращает число снятых."""
    index_path = memdir / "MEMORY.md"
    if not index_path.is_file():
        return 0
    text, _ = memclean.read_text(index_path)
    kept = [ln for ln in text.split("\n") if not _entry_targets(ln, basename)]
    removed = len(text.split("\n")) - len(kept)
    if not removed:
        return 0
    index_path.write_text("\n".join(kept), encoding="utf-8", newline="")
    check, _ = memclean.read_text(index_path)
    still = [ln for ln in check.split("\n") if _entry_targets(ln, basename)]
    if still:
        raise RuntimeError("строка индекса не снята: " + still[0])
    return removed


def archive_record(memdir: Path, mig_dir: Path, rec):
    """Перенести файл записи в mig_dir (относительный путь сохраняется)."""
    src = memdir / rec.relpath
    dst = mig_dir / rec.relpath
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    if not dst.is_file() or src.exists():
        raise RuntimeError(f"перенос файла не подтверждён: {rec.relpath}")


def migrated_dir(memdir: Path, label: str) -> Path:
    base = memdir / ".archive" / f"{label}-migrated"
    cand, i = base, 1
    while cand.exists():  # не перезаписывать чужой архив переносов
        i += 1
        cand = base.parent / f"{base.name}-{i}"
    cand.mkdir(parents=True)
    return cand


def write_report(mig_dir: Path, report: dict) -> Path:
    path = mig_dir / "REPORT.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8")
    json.loads(path.read_text(encoding="utf-8"))  # обратное чтение
    return path


# --------------------------------------------------------------- apply

def indexed_relpaths(memdir: Path) -> set:
    """Записи, на которые до переноса ссылался MEMORY.md, — по пути относительно папки,
    и только существующие файлы: битая ссылка old/x.md не подтверждает запись x.md в корне.
    Основание статуса verified (ревью #644); реализация — общий помощник в memclean
    (та же сверка нужна и memclean.apply), здесь обёртка ради существующих вызовов."""
    return memclean.indexed_relpaths(memdir)


def yaml_scalar(text) -> str:
    """Строка для шапки YAML: одна строка в двойных кавычках (JSON-строка — валидный
    YAML-скаляр), чтобы «: », «#» и кавычки в описании не ломали шапку."""
    return json.dumps(" ".join(str(text or "").split()), ensure_ascii=False)


def indexed_basenames(memdir: Path) -> set:
    """Файлы, на которые ссылается MEMORY.md после пересборки индекса."""
    index_path = memdir / "MEMORY.md"
    if not index_path.is_file():
        return set()
    text, _ = memclean.read_text(index_path)
    out = set()
    for line in text.split("\n"):
        m = memclean.ENTRY_RE.match(line)
        if m:
            out.add(m.group("target").rsplit("/", 1)[-1])
    return out


def migrate_records(memdir: Path, project: str, put_cmd: str, mig_dir: Path,
                    snapshot_dir: Path, overflow_files=(), was_indexed=frozenset()):
    """Перенос после memclean apply: всё, что не осталось в индексе (сверх
    предела memclean --max-lines, по умолчанию 60 строк).

    Решение 27.11 (ADR 0002): локально остаются только предпочтения из индекса.
    Переносятся (1) живые записи вне индекса — факты и уроки-поправки, не stale;
    (2) записи, которые memclean вытеснил за предел индекса, — из снимка (живого
    файла уже нет, копия в снимке). Возвращает (перенесённые, не перенесённые).
    После первого отказа остальные записи папки не пишутся: папка всё равно
    вернётся к снимку (migrate_folder), а каждая записанная страница — ручная
    уборка в gbrain. Отказ после записи (архивация, индекс) — в не перенесённые
    с rc None: страница уже в gbrain, slug в отчёте.
    """
    keep = indexed_basenames(memdir)
    records = memclean.load_records(memdir)
    ordered = memclean.mark_stale(records)
    # Остаётся локально только предпочтение из индекса; факт уходит всегда
    # (даже verified в индексе — его строка индекса снимается после переноса).
    live = [r for r in ordered if not r.reasons
            and (r.category == "fact" or r.basename not in keep)]
    from_snapshot = []
    for rp in overflow_files:
        if (snapshot_dir / rp).is_file():
            from_snapshot.append(memclean.Record(snapshot_dir, rp))
    migrated, not_migrated = [], []
    for rec, is_live in [(r, True) for r in live] + [(r, False) for r in from_snapshot]:
        slug = make_slug(project, rec.basename)
        origin = "live" if is_live else "snapshot"
        try:
            rc, err = put_page(put_cmd, build_page(
                rec, project, slug, was_indexed=rec.relpath in was_indexed))
        except Exception as exc:  # страница не писалась — отказ до записи
            rc, err = None, f"до записи: {exc!r}"
        if rc != 0:
            not_migrated.append({"file": rec.relpath, "slug": slug, "from": origin,
                                 "rc": rc, "stderr": err})
            break
        if is_live:
            try:
                archive_record(memdir, mig_dir, rec)
                remove_index_lines(memdir, rec.basename)
            except Exception as exc:  # страница уже в gbrain — slug не терять
                not_migrated.append({"file": rec.relpath, "slug": slug, "from": origin,
                                     "rc": None, "stderr": f"после записи: {exc!r}",
                                     "page_in_gbrain": True})
                break
        migrated.append({"slug": slug, "file": rec.relpath,
                         "title": rec.name or stem_of(rec.basename),
                         "kind": rec.category, "from": origin})
    return migrated, not_migrated


def slug_collisions(memdir: Path, project: str) -> dict:
    """slug → записи, которые дали бы одну страницу gbrain.

    Проверка до любых изменений папки: перебираются все не-stale записи —
    надмножество того, что уйдёт в gbrain (факты, уроки вне индекса,
    вытесненные за предел)."""
    ordered = memclean.mark_stale(memclean.load_records(memdir))
    by_slug = {}
    for rec in ordered:
        if not rec.reasons:
            by_slug.setdefault(make_slug(project, rec.basename), []).append(rec.relpath)
    return {slug: files for slug, files in by_slug.items() if len(files) > 1}


def collision_message(collisions: dict) -> str:
    listed = "; ".join(f"{slug} ← {', '.join(files)}"
                       for slug, files in sorted(collisions.items()))
    return "разные записи дают одну страницу gbrain, переименуйте файлы: " + listed


def rollback_folder(memdir: Path, label: str) -> dict:
    """Вернуть живую папку к снимку memclean — тот же код, что memclean restore.

    Возвращает {"ok": ..., files, kept_dir, kept_files[, "error"]}: ok — папка
    побайтно равна снимку (restore прошёл и его сверка сошлась); любой сбой
    или расхождение — не исключение: отчёт и сводка рассказывают о нём и о
    ручном restore, иначе папка осталась бы в промежуточном состоянии молча.
    rolled_back в отчёте true только при ok=True."""
    try:
        res = memclean.restore_folder(memdir, label, allow_claude=True)
    except Exception as exc:
        return {"ok": False, "error": str(exc) or repr(exc)}
    out = {"ok": bool(res.get("verified")), "files": res["files"],
           "kept_dir": res.get("kept_dir"),
           "kept_files": res.get("kept_files", 0)}
    if not out["ok"]:
        out["error"] = (res.get("verify_error")
                        or "restore не подтвердил совпадение папки со снимком")
    return out


def migrate_folder(memdir: Path, project: str, put_cmd: str,
                   max_lines: int = memclean.DEFAULT_MAX_LINES) -> dict:
    """Проверка slug, memclean apply папки, перенос и REPORT.json — «всё или откат».

    Предел строк индекса — max_lines (целое ≥ 1, по умолчанию 60), передаётся
    в memclean.apply; N < 1 — Refused из run_apply до первой мутации папки.
    Отказ до изменений (совпадение slug; сорванный снимок — из memclean) —
    memclean.Refused: папка не тронута. Отказ записи после apply — живая папка
    возвращается к снимку (rollback_folder), REPORT.json всё равно пишется в
    .archive/<метка>-migrated/ и перечисляет записанные в gbrain страницы
    (ручная уборка) и отказы.
    """
    collisions = slug_collisions(memdir, project)
    if collisions:
        raise memclean.Refused(collision_message(collisions))
    was_indexed = indexed_relpaths(memdir)  # индекс ДО пересборки: основание verified
    stats = memclean.run_apply(memdir, max_lines, allow_claude=True)
    mig_dir = migrated_dir(memdir, stats["label"])
    migrated, not_migrated = migrate_records(
        memdir, project, put_cmd, mig_dir,
        memdir / ".archive" / stats["label"], stats.get("overflow_files", ()),
        was_indexed)
    rollback = None
    if not_migrated:
        rollback = rollback_folder(memdir, stats["label"])
    report = {
        "label": stats["label"],
        "project": project,
        "dir": str(memdir),
        "put_cmd": put_cmd,
        "rolled_back": rollback is not None and rollback["ok"],
        "rollback": rollback,
        "migrated": migrated,
        "not_migrated": not_migrated,
    }
    report_path = write_report(mig_dir, report)
    return {"dir": str(memdir), "project": project, "stats": stats,
            "migrated": migrated, "not_migrated": not_migrated,
            "rollback": rollback, "rolled_back": report["rolled_back"],
            "mig_dir": mig_dir, "report_path": report_path}


def print_folder_failures(res: dict):
    for e in res["not_migrated"]:
        print(f"Не перенесено: {e['file']} — rc {e['rc']}: {e['stderr']}")


def gbrain_pages(res: dict) -> list:
    """slug страниц, записанных в gbrain за этот запуск, — после отката это список
    для ручной уборки: перенесённые плюс те, чей файл не перенёсся после записи."""
    return ([e["slug"] for e in res["migrated"]]
            + [e["slug"] for e in res["not_migrated"] if e.get("page_in_gbrain")])


def print_rollback(res: dict):
    """Строки сводки об откате — для apply и apply-all; без отката ничего не печатает."""
    rollback = res["rollback"]
    if rollback is None:
        return
    label = res["stats"]["label"]
    if rollback["ok"]:
        print(f"Откат: папка возвращена к снимку {label} "
              f"({rollback['files']} файлов)")
    else:
        print(f"Откат НЕ выполнен: {rollback['error']}. Папка может остаться в "
              f"промежуточном состоянии; ручной откат — memclean.py restore "
              f"--dir <папка> {label}")
    written = len(gbrain_pages(res))
    if written:
        print(f"Записано в gbrain до отказа страниц: {written} — "
              f"убрать вручную, slugs в отчёте")


def cmd_apply(args):
    put_cmd = args.put_cmd or default_put_cmd()
    try:
        res = migrate_folder(Path(args.dir), args.project, put_cmd,
                             args.max_lines)
    except memclean.Refused as exc:
        memclean.refuse(str(exc))
    label = res["stats"]["label"]
    mig_name = res["mig_dir"].name
    done, failed = len(res["migrated"]), len(res["not_migrated"])
    rolled = res["rolled_back"]
    print(f"Снимок memclean: .archive/{label} "
          f"({res['stats']['snapshot_files']} файлов)")
    print(f"Перенесено в gbrain: {done} из {done + failed} записей")
    print_folder_failures(res)
    print_rollback(res)
    kept = ("копии файлов записей; сами записи вернулись в папку" if rolled
            else "файлы записей сохранены")
    print(f"Архив переносов: .archive/{mig_name} ({kept})")
    print(f"Отчёт: .archive/{mig_name}/REPORT.json")
    if res["stats"]["routes_cut"]:
        print(memclean.routes_warning(res["stats"]["routes_cut"],
                                      res["stats"]["max_lines"]))
    if not rolled:
        print(f"Откат файлов: memclean.py restore --dir <папка> {label}; "
              f"страницы gbrain этим инструментом не удаляются — slugs в отчёте")
    if failed:
        sys.exit(1)


# --------------------------------------------------------------- apply-all

def project_name(folder_name: str) -> str:
    name = folder_name
    if name.startswith(DEV_PREFIX):
        name = name[len(DEV_PREFIX):]
    return name.lstrip("-")


def cmd_apply_all(args):
    root = Path(args.root)
    if not root.is_dir():
        memclean.refuse(f"корень не найден: {root}")
    put_cmd = args.put_cmd or default_put_cmd()
    processed, refused = [], []
    skipped = {"no_memory": 0, "path_rule": 0, "empty": 0}
    for sub in sorted(root.iterdir()):
        memdir = sub / "memory"
        if not memdir.is_dir():
            skipped["no_memory"] += 1
            continue
        posix = memdir.resolve().as_posix()
        if "claude-tmp" in posix or "scratchpad" in posix:
            skipped["path_rule"] += 1
            continue
        if not memclean.load_records(memdir):
            skipped["empty"] += 1
            continue
        try:
            processed.append(migrate_folder(memdir, project_name(sub.name),
                                            put_cmd, args.max_lines))
        except memclean.Refused as exc:  # отказ по одной папке не мешает остальным
            print(f"Отказ: {memdir} — {exc}", file=sys.stderr)
            refused.append(str(memdir))
    total_done = sum(len(r["migrated"]) for r in processed)
    total_failed = sum(len(r["not_migrated"]) for r in processed)
    for res in processed:
        print(f"{res['dir']} — проект {res['project']}: "
              f"перенесено {len(res['migrated'])}, "
              f"не перенесено {len(res['not_migrated'])}")
        print_folder_failures(res)
        print_rollback(res)
    for memdir in refused:
        print(f"Отказ, папка не тронута: {memdir} (причина — «Отказ:» в stderr)")
    print(f"Пропущено папок: {sum(skipped.values())} "
          f"(без memory {skipped['no_memory']}, "
          f"claude-tmp/scratchpad {skipped['path_rule']}, "
          f"пустых {skipped['empty']})")
    print(f"Итого: папок {len(processed)}, перенесено {total_done}, "
          f"не перенесено {total_failed}, отказов по папкам {len(refused)}")
    if total_failed or refused:
        sys.exit(1)


# --------------------------------------------------------------- plan

def plan_report(memdir: Path, project: str) -> dict:
    """Только чтение: раскладка записей по memclean + будущие slugs."""
    files = memclean.iter_relpaths(memdir)
    records = memclean.load_records(memdir)
    ordered = memclean.mark_stale(records)
    live = [r for r in ordered if not r.reasons]
    stale_recs = [r for r in ordered if r.reasons]
    copies = sorted(rp for rp in files
                    if memclean.file_kind(rp) == "index_copy")

    def example(rec):
        return {"file": rec.relpath, "name": rec.name,
                "description": rec.desc}

    stale_examples = [{"file": r.relpath, "name": r.name,
                       "description": r.desc,
                       "reasons": sorted(r.reasons)} for r in stale_recs]
    stale_examples += [{"file": rp, "name": None, "description": None,
                        "reasons": ["index_copy"]} for rp in copies]

    def group(category, action, examples):
        return {"action": action,
                "count": sum(1 for r in live if r.category == category),
                "examples": examples[:PLAN_EXAMPLES]}

    return {
        "dir": str(memdir),
        "project": project,
        "groups": {
            "preference": group("preference", "индекс до 60, остальное в gbrain",
                                [example(r) for r in live
                                 if r.category == "preference"]),
            "fact": group("fact", "gbrain",
                          [{**example(r),
                            "slug": make_slug(project, r.basename)}
                           for r in live if r.category == "fact"]),
            "unknown": group("unknown", "остаётся",
                             [example(r) for r in live
                              if r.category == "unknown"]),
            "stale": {"action": "архив",
                      "count": len(stale_recs) + len(copies),
                      "examples": stale_examples[:PLAN_EXAMPLES]},
        },
    }


def print_plan(report: dict):
    titles = {"preference": "preference (до 60 в индексе остаются, остальные — в gbrain)",
              "fact": "fact (в gbrain)",
              "unknown": "unknown (остаётся)",
              "stale": "stale (в архив)"}
    print(f"Папка: {report['dir']}")
    print(f"Проект: {report['project']}")
    for key in ("preference", "fact", "unknown", "stale"):
        g = report["groups"][key]
        print(f"{titles[key]}: {g['count']}")
        for e in g["examples"]:
            line = f"  - {e.get('name') or e['file']}"
            if e.get("description"):
                line += f" — {e['description']}"
            if key == "fact":
                line += f" → slug: {e['slug']}"
            if key == "stale":
                line += f" (причины: {', '.join(e['reasons'])})"
            print(line)
    print(f"(в группах показано до {PLAN_EXAMPLES} примеров)")


def cmd_plan(args):
    memdir = Path(args.dir)
    if not memdir.is_dir():
        memclean.refuse(f"папка не найдена: {memdir}")
    report = plan_report(memdir, args.project)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print_plan(report)


# --------------------------------------------------------------- CLI

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="memmigrate",
        description="Переносит локальную память Claude в gbrain (кроме предпочтений индекса). "
                    "Ничего не удаляет — файлы записей уходят в архив.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="только чтение: раскладка и slugs")
    p_plan.add_argument("--dir", required=True)
    p_plan.add_argument("--project", required=True)
    p_plan.add_argument("--json", action="store_true",
                        help="полный отчёт JSON вместо краткой сводки")
    p_plan.set_defaults(func=cmd_plan)

    p_apply = sub.add_parser("apply", help="memclean apply и перенос фактов "
                                           "в gbrain по одной папке")
    p_apply.add_argument("--dir", required=True)
    p_apply.add_argument("--project", required=True)
    p_apply.add_argument("--allow-claude-projects", required=True,
                         action="store_true",
                         help="явное разрешение на apply (защита от "
                              "случайного запуска по настоящей памяти)")
    p_apply.add_argument("--put-cmd", default=None,
                         help="подставить свою команду записи (в тестах); "
                              "по умолчанию gbrain_put.py из <корень>/Dev/"
                              "gbrain-context/scripts")
    p_apply.add_argument("--max-lines", type=int,
                         default=memclean.DEFAULT_MAX_LINES,
                         help="предел строк-записей индекса "
                              "(по умолчанию 60)")
    p_apply.set_defaults(func=cmd_apply)

    p_all = sub.add_parser("apply-all", help="то же по каждому R/*/memory, "
                                             "одна сводка")
    p_all.add_argument("--root", required=True)
    p_all.add_argument("--allow-claude-projects", required=True,
                       action="store_true",
                       help="явное разрешение на apply-all")
    p_all.add_argument("--put-cmd", default=None,
                       help="подставить свою команду записи (в тестах)")
    p_all.add_argument("--max-lines", type=int,
                       default=memclean.DEFAULT_MAX_LINES,
                       help="предел строк-записей индекса (по умолчанию 60)")
    p_all.set_defaults(func=cmd_apply_all)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
