#!/usr/bin/env python3
"""memclean — держит локальную авто-память Claude малой и точной. Ничего не удаляет.

Локальная память живёт в ~/.claude/projects/<проект>/memory/: записи *.md с
шапкой frontmatter (name, description, metadata.type: user|feedback|project|
reference) и индекс MEMORY.md (харнесс читает первые строки индекса).

Подкоманды:
  scan --dir ПАПКА [--json]   только чтение: раскладка записей, stale, мёртвые
                              ссылки, дубли, вне индекса; JSON или сводка.
  apply --dir ПАПКА [--max-lines N] [--allow-claude-projects]
                              снимок всей папки в <папка>/.archive/<метка>/,
                              затем stale-записи и записи сверх предела уходят
                              в архив, metadata пополняется status/status_basis/
                              checked (правило #199: предпочтение, на которое
                              ссылался MEMORY.md до apply, — verified/in-index
                              и дата apply; остальные — hypothesis и пустой
                              checked; уже стоящий статус не трогается),
                              индекс пересобирается (preference + verified,
                              не больше N строк-ссылок, маршруты на вспомогательные
                              индексы — в счёт). С диска вне архива ничего не
                              удаляется; откат — restore.
  restore --dir ПАПКА МЕТКА   вернуть папку к состоянию снимка побайтово;
                              файл, изменённый другим писателем во время
                              отката, не затирается, и тогда код выхода 1.
  fix-status --dir ПАПКА [--allow-claude-projects] [--dry-run]
                              для уже убранных папок: предпочтение из ТЕКУЩЕГО
                              MEMORY.md со status: hypothesis и пустым checked
                              переписывается на verified/in-index, checked —
                              сегодня; перед правкой снимок в
                              .archive/<метка>-fix-status, откат — restore;
                              вне индекса, факты, непустой checked и иной
                              статус не трогаются; dry-run только перечисляет.

Раскладка записей: preference (user/feedback), fact (project/reference —
кандидат на перенос в gbrain, здесь только помечается), unknown.
stale: запись без шапки, дубли (тот же name или почти то же description),
старые копии индекса. Мёртвая ссылка на путь, которого нет на этой машине
(~/…, /…), только попадает в отчёт: запись остаётся и раскладывается как обычно —
путь бывает на боевом сервере, в URL или на прежней машине, а урок действует.

Границы честности:
- поиск путей в тексте — эвристика по явным токенам ~/… и /…; URL и вложенные
  слова не проверяются; ложные срабатывания видны в отчёте и лечатся restore;
- предел --max-lines считается по всем строкам-ссылкам `- [..](..)` итогового
  индекса, включая строки-маршруты на вспомогательные индексы; маршруты занимают
  место первыми, новые записи — в оставшееся; маршрутов больше предела — остаются
  первые N и в сводке предупреждение;
- описания почти-дублей сравниваются по нормализованному тексту с порогом
  похожести 0.9 (difflib); первый по алфавиту пути остаётся.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
from difflib import SequenceMatcher
from pathlib import Path


def write_text_atomic(path: Path, text: str) -> None:
    """Живой файл памяти не перезаписывается на месте: временный файл в той же папке,
    fsync, права прежнего файла, os.replace. Сбой записи оставляет прежний файл целым
    (находка Codex на #649: усечение при ошибке записи)."""
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        mode = path.stat().st_mode & 0o777 if path.exists() else None
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


DEFAULT_MAX_LINES = 60
DUP_RATIO = 0.9          # порог «почти одинаковое description»
DESC_CLIP = 160          # обрезка описания в новой строке индекса
PREFERENCE_TYPES = {"user", "feedback"}
FACT_TYPES = {"project", "reference"}
PREFIX_TYPES = ("user_", "feedback_", "project_", "reference_")
COPY_MARKERS_RE = re.compile(r"\.(?:bak|shortened|orig|old)(?:\.|$)")  # маркер копии на месте расширения
COPY_BEFORE_PREFIX = ".before-"
ENTRY_RE = re.compile(r"^- \[(?P<title>.*?)\]\((?P<target>[^()\s]+\.md)\)")
LINK_RE = re.compile(r"\[(?P<title>.*?)\]\((?P<target>[^()\s]+\.md)\)")
TILDE_RE = re.compile(r"(?<![\w./~])~/[^\s`\"'\)\]\},;*]+")
ABS_RE = re.compile(
    r"(?<![\w~/.-])/(?:[A-Za-z0-9.][A-Za-z0-9._-]*/)+[A-Za-z0-9.][A-Za-z0-9._-]*"
)


# --------------------------------------------------------------- базовые утилиты

def iter_relpaths(folder: Path):
    """Все файлы папки, кроме всего внутри любых .archive-каталогов."""
    out = []
    for p in sorted(folder.rglob("*")):
        if ".archive" in p.parts:
            continue
        if p.is_file():
            out.append(p.relative_to(folder).as_posix())
    return out


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def read_text(path: Path, strict=False):
    data = path.read_bytes()
    try:
        return data.decode("utf-8"), True
    except UnicodeDecodeError:
        if strict:
            return None, False
        return data.decode("utf-8", errors="replace"), False


def is_claude_projects_memory(path: Path) -> bool:
    """Настоящая память Claude живёт в .../.claude/projects/<проект>/memory."""
    parts = path.resolve().parts
    return ".claude" in parts and "projects" in parts


def file_kind(relpath: str) -> str:
    base = relpath.rsplit("/", 1)[-1]
    if base.startswith(COPY_BEFORE_PREFIX) or COPY_MARKERS_RE.search(base):
        return "index_copy"
    if base == "MEMORY.md":
        return "index"
    if base.startswith("INDEX_"):
        return "topic_index"
    return "record"


# --------------------------------------------------------------- frontmatter

def parse_frontmatter(text: str):
    """Строки шапки (между --- и ---) или None, если шапки нет."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return lines[1:i]
    return None


_FM_TOP_RE = re.compile(r"^([A-Za-z0-9_-]+):\s*(.*)$")
_FM_CHILD_RE = re.compile(r"^\s+([A-Za-z0-9_-]+):\s*(.*)$")


def _clean(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value


def parse_fields(fm_lines):
    """(верхнеуровневые ключи, дети metadata, metadata-строка была inline)."""
    top, meta, inline = {}, {}, False
    in_meta = False
    for ln in fm_lines:
        if re.match(r"^metadata:\s*$", ln):
            in_meta = True
            continue
        if re.match(r"^metadata:\s+\S", ln):
            inline = True
            in_meta = False
            continue
        if ln[:1] not in (" ", "\t"):
            in_meta = False
            m = _FM_TOP_RE.match(ln)
            if m and m.group(1) not in top:
                top[m.group(1)] = _clean(m.group(2))
        elif in_meta:
            m = _FM_CHILD_RE.match(ln)
            if m and m.group(1) not in meta:
                meta[m.group(1)] = _clean(m.group(2))
    return top, meta, inline


# --------------------------------------------------------------- мёртвые пути

def extract_paths(text: str):
    """Явные токены путей ~/… и /… (без URL, шаблонов и вложений в слова)."""
    out = []
    for m in TILDE_RE.finditer(text):
        out.append(m.group(0).rstrip(".,;:"))
    for m in ABS_RE.finditer(text):
        tok = m.group(0).rstrip(".,;:")
        if "://" in tok:
            continue
        out.append(tok)
    seen, uniq = set(), []
    for tok in out:
        if tok not in seen:
            seen.add(tok)
            uniq.append(tok)
    return uniq


def expand_tilde_path(target: str) -> Path:
    """Общее правило раскрытия ~ в цели строки-ссылки индекса и токене пути из
    текста записи: ~ раскрывается только перед /; ~draft.md и ~nouser/x.md —
    обычные пути, expanduser на них падает (нет такого пользователя) и всю
    уборку роняет (#639). Пути из argv сюда не попадают — там expanduser
    остаётся как был."""
    return Path(target).expanduser() if target.startswith("~/") else Path(target)


def path_exists(token: str) -> bool:
    try:
        return expand_tilde_path(token).exists()
    except (OSError, ValueError):
        # непроходимый путь (нет прав на каталог и т.п.) — недостижим;
        # не тихо: токен попадает в отчёт мёртвых ссылок
        return False


# --------------------------------------------------------------- записи

class Record:
    __slots__ = ("relpath", "basename", "text", "strict", "fm_lines", "top",
                 "meta", "inline_meta", "name", "desc", "mtype", "status",
                 "checked", "category", "reasons")

    def __init__(self, folder: Path, relpath: str):
        self.relpath = relpath
        self.basename = relpath.rsplit("/", 1)[-1]
        text, strict = read_text(folder / relpath, strict=True)
        self.text = text
        self.strict = strict
        self.fm_lines = parse_frontmatter(text) if text is not None else None
        self.top, self.meta, self.inline_meta = {}, {}, False
        if self.fm_lines is not None:
            self.top, self.meta, self.inline_meta = parse_fields(self.fm_lines)
        self.name = self.top.get("name") or None
        self.desc = self.top.get("description") or None
        self.mtype = (self.meta.get("type") or self.top.get("type")
                      or self._prefix_type())
        self.status = self.meta.get("status") or None
        self.checked = self.meta.get("checked") or None
        self.category = self._categorize()
        self.reasons = []

    def _prefix_type(self):
        for pref in PREFIX_TYPES:
            if self.basename.startswith(pref):
                return pref[:-1]
        return "unknown"

    def _categorize(self):
        if self.mtype in PREFERENCE_TYPES:
            return "preference"
        if self.mtype in FACT_TYPES:
            return "fact"
        return "unknown"

    def has_frontmatter(self):
        return self.fm_lines is not None

    def norm_desc(self):
        if not self.desc:
            return ""
        return re.sub(r"[^\w]+", " ", self.desc.lower()).strip()


def load_records(folder: Path):
    records = {}
    for rp in iter_relpaths(folder):
        if file_kind(rp) == "record" and rp.endswith(".md"):
            records[rp] = Record(folder, rp)
    return records


def mark_stale(records):
    """Причины stale: без шапки, дубли name/description. Мёртвые пути только
    собираются в отчёт (dead_links) и причиной stale не служат."""
    ordered = [records[rp] for rp in sorted(records)]
    for rec in ordered:
        if not rec.has_frontmatter():
            rec.reasons.append("no_frontmatter")
    seen_names, kept_descs = {}, []
    for rec in ordered:
        if rec.name:
            if rec.name in seen_names:
                rec.reasons.append("duplicate_name")
            else:
                seen_names[rec.name] = rec.relpath
        norm = rec.norm_desc()
        if norm:
            dup = None
            for other_norm, other_rel in kept_descs:
                if other_norm == norm:
                    dup = other_rel
                    break
                sm = SequenceMatcher(None, norm, other_norm)
                if sm.real_quick_ratio() < DUP_RATIO:
                    continue
                if sm.quick_ratio() < DUP_RATIO:
                    continue
                if sm.ratio() >= DUP_RATIO:
                    dup = other_rel
                    break
            if dup:
                rec.reasons.append("duplicate_description")
            else:
                kept_descs.append((norm, rec.relpath))
    return ordered


# --------------------------------------------------------------- scan

def scan(folder: Path):
    files = iter_relpaths(folder)
    kinds = {}
    for rp in files:
        kinds.setdefault(file_kind(rp), []).append(rp)
    records = load_records(folder)
    ordered = mark_stale(records)

    index_rel = next((rp for rp in files if file_kind(rp) == "index"), None)
    index_targets = set()
    if index_rel:
        text, _ = read_text(folder / index_rel)
        for m in LINK_RE.finditer(text):
            target = m.group("target")
            index_targets.add(target)
            index_targets.add(target.rsplit("/", 1)[-1])
    by_key = {}
    for rec in ordered:
        by_key[rec.relpath] = rec
        by_key.setdefault(rec.basename, rec)
    outside = [rec.relpath for rec in ordered
               if rec.relpath not in index_targets
               and rec.basename not in index_targets]

    dead_links = []
    for rp in files:
        if not rp.endswith(".md"):
            continue
        text, _ = read_text(folder / rp)
        for tok in extract_paths(text):
            if not path_exists(tok):
                dead_links.append({"file": rp, "path": tok})

    stale = {}
    for rec in ordered:
        for reason in rec.reasons:
            stale.setdefault(reason, []).append(rec.relpath)
    stale["index_copy"] = sorted(kinds.get("index_copy", []))

    categories = {"preference": 0, "fact": 0, "unknown": 0}
    for rec in ordered:
        categories[rec.category] += 1

    gbrain = [rec.relpath for rec in ordered
              if rec.category == "fact" and not rec.reasons]
    missing_status = [rec.relpath for rec in ordered
                      if rec.has_frontmatter() and not rec.status]
    missing_checked = [rec.relpath for rec in ordered
                       if rec.has_frontmatter() and rec.checked is None]

    entry_lines = 0
    if index_rel:
        text, _ = read_text(folder / index_rel)
        entry_lines = sum(1 for ln in text.splitlines() if ENTRY_RE.match(ln))

    return {
        "dir": str(folder),
        "totals": {
            "md_files": sum(1 for rp in files if rp.endswith(".md")),
            "files": len(files),
            "records": len(ordered),
            "topic_indexes": len(kinds.get("topic_index", [])),
            "index_copies": len(kinds.get("index_copy", [])),
        },
        "categories": categories,
        "stale": stale,
        "dead_links": dead_links,
        "outside_index": outside,
        "gbrain_candidates": gbrain,
        "metadata_missing": {"status": missing_status, "checked": missing_checked},
        "index_entries": entry_lines,
    }


def print_summary(report):
    t = report["totals"]
    stale = {k: len(v) for k, v in report["stale"].items()}
    print(f"Папка: {report['dir']}")
    print(
        f"Файлы: {t['md_files']} .md (всего {t['files']}) — записей "
        f"{t['records']}, тематических индексов {t['topic_indexes']}, "
        f"копий индекса {t['index_copies']}"
    )
    c = report["categories"]
    print(f"Раскладка: preference {c['preference']}, fact {c['fact']}, "
          f"unknown {c['unknown']}")
    print(
        "stale: без шапки {0}, дубли name {1}, "
        "дубли description {2}, копии индекса {3}".format(
            stale.get("no_frontmatter", 0),
            stale.get("duplicate_name", 0),
            stale.get("duplicate_description", 0),
            stale.get("index_copy", 0),
        )
    )
    files_with_dead = len({d["file"] for d in report["dead_links"]})
    print(f"Мёртвых ссылок на пути: {len(report['dead_links'])} "
          f"(в {files_with_dead} файлах; мёртвый путь сам по себе запись "
          f"не архивирует)")
    print(f"Вне индекса MEMORY.md: {len(report['outside_index'])} записей")
    print(f"Кандидаты в gbrain (fact): {len(report['gbrain_candidates'])}")
    print(f"Строк-записей в индексе: {report['index_entries']}")


# --------------------------------------------------------------- снимок

def write_snapshot(folder: Path, label_dir: Path):
    """Полный снимок папки (кроме .archive) + MANIFEST.json с sha256.
    Возвращает список относительных путей; при любой ошибке стирает метку."""
    files = iter_relpaths(folder)
    try:
        manifest_files = {}
        for rp in files:
            src = folder / rp
            dst = label_dir / rp
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            manifest_files[rp] = sha256_of(dst)
        manifest = {
            "label": label_dir.name,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "files": manifest_files,
        }
        (label_dir / "MANIFEST.json").write_text(
            json.dumps(manifest, indent=1, ensure_ascii=False),
            encoding="utf-8",
        )
        # обратное чтение: каждый файл снимка на месте и не искажён
        saved = json.loads((label_dir / "MANIFEST.json").read_text(
            encoding="utf-8"))["files"]
        if len(saved) != len(files):
            raise RuntimeError("снимок неполный")
        for rp, digest in saved.items():
            if sha256_of(label_dir / rp) != digest:
                raise RuntimeError(f"снимок искажён: {rp}")
    except Exception:
        shutil.rmtree(label_dir, ignore_errors=True)
        raise
    return files


# --------------------------------------------------------------- metadata

def enrich_metadata(rec: Record, folder: Path, status: str = "hypothesis",
                    basis: str | None = None, checked: str = "") -> bool:
    """Дописать metadata.status/checked, если их нет. Существующее не трогать.
    Для верифицированного предпочтения (правило #199) вместе со статусом
    дописывается status_basis и дата apply в checked."""
    if not rec.strict:
        return False
    if rec.inline_meta:
        return False
    add = {}
    if "status" not in rec.meta:
        add["status"] = status
        if status == "verified" and basis:
            add["status_basis"] = basis
    if "checked" not in rec.meta:
        add["checked"] = checked
    if not add:
        return False
    eol = "\r\n" if "\r\n" in rec.text else "\n"
    lines = rec.text.splitlines(keepends=True)
    close = None
    meta_idx = None
    block_end = None
    for i, ln in enumerate(lines):
        stripped = ln.strip()
        if i > 0 and stripped == "---":
            close = i
            break
    if close is None:
        return False
    for i in range(1, close):
        if re.match(r"^metadata:\s*$", lines[i]):
            meta_idx = i
            block_end = i + 1
            while block_end < close and lines[block_end][:1] in (" ", "\t"):
                block_end += 1
            break
    additions = "".join(f"  {k}: {v}{eol}" if v else f"  {k}:{eol}"
                        for k, v in add.items())
    if meta_idx is None:
        lines.insert(close, f"metadata:{eol}")
        lines.insert(close + 1, additions)
    else:
        lines.insert(block_end, additions)
    new_text = "".join(lines)
    write_text_atomic(folder / rec.relpath, new_text)
    fm = parse_frontmatter(new_text)
    top, meta, _ = parse_fields(fm)
    return "status" in meta and "checked" in meta


# --------------------------------------------------------------- индекс

def single_line(rec: Record):
    base = rec.desc or rec.name or rec.basename
    line = " ".join(base.split())
    if len(line) > DESC_CLIP:
        line = line[:DESC_CLIP - 1].rstrip() + "…"
    return line


def link_relpath(folder: Path, target: str):
    """Цель строки-ссылки индекса → относительный путь внутри папки либо None
    (цель вне папки). ./ и ../ нормализуются; абсолютная ссылка (и ~/…),
    лежащая внутри папки, приводится к относительному пути (по resolve, с
    разворотом симлинков) — иначе строка ведёт на тот же файл, но не
    сравнивается с набором архивируемых относительных путей. ~ раскрывается
    только перед / (expand_tilde_path): ~draft.md — обычное имя файла."""
    path = expand_tilde_path(target)
    if not path.is_absolute():
        if os.path.normpath(target).startswith(".."):
            return None
        # Каталог в пути раскрывается по resolve, как в indexed_relpaths: ссылка
        # alias/x.md, где alias — симлинк на эту же папку, ведёт на запись x.md,
        # а не на отдельный файл чужой «папки» (#639); «..» после симлинка
        # считается по настоящему каталогу, а не по тексту пути. Имя файла не
        # раскрывается: симлинк-файл остаётся своим путём, как его видит
        # iter_relpaths.
        p = folder / target
        if p.name in ("", ".", ".."):
            return None
        try:
            parent = p.parent.resolve().relative_to(folder.resolve())
        except (OSError, ValueError):  # каталог-симлинк ведёт вне папки
            return None
        return (parent / p.name).as_posix()
    try:
        return path.resolve().relative_to(folder.resolve()).as_posix()
    except (OSError, ValueError):  # путь недоступен или вне папки
        return None


def indexed_relpaths(memdir: Path) -> set:
    """Записи, на которые сейчас ссылается MEMORY.md папки, — по пути
    относительно папки и только существующие файлы внутри неё: битая ссылка
    old/x.md не подтверждает запись x.md в корне (ревью #644). Общий помощник
    для основания статуса verified (правило #199): его зовут и memclean.apply
    (индекс до пересборки), и memmigrate (индекс до переноса)."""
    index_path = memdir / "MEMORY.md"
    if not index_path.is_file():
        return set()
    text, _ = read_text(index_path)
    out = set()
    root = memdir.resolve()
    for line in text.split("\n"):
        m = ENTRY_RE.match(line)
        if not m:
            continue
        # ~/… раскрывается: ссылка ~/memory/x.md на файл папки — та же запись (#639).
        # Общее правило — expand_tilde_path: только префикс ~/,
        # ~draft.md — обычное имя файла, expanduser на нём падает.
        raw = m.group("target")
        target = (memdir / expand_tilde_path(raw)).resolve()
        try:
            rel = target.relative_to(root).as_posix()
        except ValueError:
            continue  # ссылка вне папки памяти
        if target.is_file():
            out.add(rel)
    return out


def rebuild_index(folder: Path, candidates, all_records, max_lines,
                  archiving=frozenset()):
    """Пересобрать MEMORY.md: после apply каждая строка-ссылка ведёт на файл,
    который остался в папке, и всех строк-ссылок не больше max_lines.

    archiving — относительные пути файлов, которые этот же apply убирает из
    папки (stale-записи, копии индекса): в момент пересборки они ещё на диске,
    но их строки снимаются. Место в пределе делится по порядку: строки-маршруты
    (на не-записи — тематические индексы и т.п., файл существует), затем
    сохранённые строки кандидатов, затем новые строки для кандидатов вне
    индекса. Маршрутов больше предела — остаются первые max_lines, записи в
    индекс не попадают (routes_cut > 0 — предупреждение в сводке).
    Строка-запись сохраняется, только если ведёт точно на путь записи: строка
    по одному имени файла на запись в подпапке ведёт в никуда и заменяется
    новой строкой с настоящим путём. Цель строки сравнивается с набором
    архивируемых по нормализованному пути (./ и ../; абсолютная ссылка внутри
    папки → относительный путь); строка, чья цель внутри папки отсутствует на
    диске или уходит в архив, в индекс не попадает; цель вне папки — маршрут
    только если существует.
    Возвращает dict: overflow — relpath записей сверх предела (уходят в архив),
    kept — пути записей в индексе, routes, routes_cut."""
    index_path = folder / "MEMORY.md"
    if index_path.exists():
        text, _ = read_text(index_path)
        lines = text.split("\n")
    else:
        lines = ["# Memory Index", ""]

    cand_rels = {rec.relpath for rec in candidates}
    by_rel = {rec.relpath: rec for rec in all_records}

    routes, kept_entries, entry_idx = [], [], set()
    seen = set()   # одна строка на запись: вторая строка той же записи снимается
    for idx, ln in enumerate(lines):
        m = ENTRY_RE.match(ln)
        if not m:
            continue
        entry_idx.add(idx)
        rel = link_relpath(folder, m.group("target"))
        rec = by_rel.get(rel) if rel is not None else None
        if rec is not None:
            if rec.relpath in cand_rels and rec.relpath not in seen:
                seen.add(rec.relpath)
                kept_entries.append((idx, rec))
            continue  # запись вне кандидатов (гипотеза, unknown) — строка снимается
        if rel is not None:
            if (folder / rel).is_file() and rel not in archiving:
                routes.append((idx, ln))
        elif path_exists(str(folder / expand_tilde_path(m.group("target")))):
            routes.append((idx, ln))  # цель вне папки — архивация её не трогает

    n_routes = min(len(routes), max_lines)
    routes_cut = len(routes) - n_routes
    room = max_lines - n_routes
    kept_ok = kept_entries[:room]
    overflow = [rec for _, rec in kept_entries[room:]]
    had_line = {rec.relpath for _, rec in kept_entries}
    had_line |= {rec.basename for _, rec in kept_entries}
    fresh = [rec for rec in sorted(candidates, key=lambda r: r.relpath)
             if rec.relpath not in had_line and rec.basename not in had_line]
    n_fresh = max(0, room - len(kept_ok))
    overflow += fresh[n_fresh:]
    fresh = fresh[:n_fresh]

    emit = {idx for idx, _ in routes[:n_routes]} | {idx for idx, _ in kept_ok}
    out = [ln for idx, ln in enumerate(lines)
           if idx not in entry_idx or idx in emit]
    out += [f"- [{single_line(rec)}]({rec.relpath})" for rec in fresh]
    while len(out) > 1 and out[-1] == "":
        out.pop()
    write_text_atomic(folder / "MEMORY.md", "\n".join(out) + "\n")
    return {"overflow": {rec.relpath for rec in overflow},
            "kept": {rec.relpath for _, rec in kept_ok}
            | {rec.relpath for rec in fresh},
            "routes": n_routes, "routes_cut": routes_cut}


def routes_warning(cut: int, max_lines: int) -> str:
    return (f"Внимание: строк-маршрутов в индексе больше предела {max_lines} — "
            f"оставлены первые {max_lines}, снято {cut}; строки-записи в индекс "
            f"не попали, записи сверх предела ушли в архив")


def print_index_summary(stats: dict):
    """Сводка об индексе после apply (memmigrate печатает только routes_warning:
    после переноса фактов число строк в индексе уже другое)."""
    links = stats["index_entries"] + stats["index_routes"]
    print(f"Индекс: {stats['index_entries']} строк-записей + "
          f"{stats['index_routes']} маршрутов = {links} строк-ссылок, "
          f"предел {stats['max_lines']} (verified-фактов среди кандидатов: "
          f"{stats['verified']})")
    if stats["routes_cut"]:
        print(routes_warning(stats["routes_cut"], stats["max_lines"]))


# --------------------------------------------------------------- apply/restore

class Refused(RuntimeError):
    """Операция отказана до первой мутации папки; сообщение — причина.
    Библиотечные функции (run_apply, restore_folder) поднимают его, CLI
    превращает в refuse (код 2) — иначе процесс бы оборвался внутри чужого
    вызова (например, apply-all по остальным папкам memmigrate)."""


def refuse(message: str):
    print(f"Отказ: {message}", file=sys.stderr)
    sys.exit(2)


def run_apply(folder: Path, max_lines: int, allow_claude: bool = False) -> dict:
    """Снимок + архивация stale/лишних + пересборка индекса.

    Все отказы (нет папки, настоящая память без явного разрешения, предел,
    сорванный снимок) — Refused до первой мутации папки. Возвращает метку
    снимка и счётчики для сводки; также используется memmigrate.py.
    """
    folder = Path(folder)
    if not folder.is_dir():
        raise Refused(f"папка не найдена: {folder}")
    if is_claude_projects_memory(folder) and not allow_claude:
        raise Refused("папка похожа на настоящую память Claude (.claude/projects); "
                      "для apply по ней нужен явный --allow-claude-projects")
    if max_lines < 1:
        raise Refused("--max-lines должен быть положительным")

    archive_root = folder / ".archive"
    if archive_root.exists() and not archive_root.is_dir():
        raise Refused(f"снимок невозможен: {archive_root} существует и не каталог")
    label = time.strftime("%Y%m%d-%H%M%S")
    label_dir = archive_root / label
    suffix = 1
    while label_dir.exists():  # не перезаписывать чужой снимок
        suffix += 1
        label_dir = archive_root / f"{label}-{suffix}"
        if suffix > 100:
            raise Refused(f"не могу подобрать свободную метку снимка: {label}-*")
    try:
        archive_root.mkdir(parents=True, exist_ok=True)
        snap_files = write_snapshot(folder, label_dir)
    except Exception as exc:  # без снимка изменений не будет
        raise Refused(f"снимок не создан, папка не менялась: {exc}") from exc

    was_indexed = indexed_relpaths(folder)  # индекс ДО пересборки: правило #199
    records = load_records(folder)
    ordered = mark_stale(records)
    stale = {rec.relpath for rec in ordered if rec.reasons}
    stale |= {rp for rp in iter_relpaths(folder)
              if file_kind(rp) == "index_copy"}
    survivors = [rec for rec in ordered if rec.relpath not in stale]
    candidates = [rec for rec in survivors
                  if rec.category == "preference" or rec.status == "verified"]

    index = rebuild_index(folder, candidates, survivors, max_lines,
                          archiving=stale)
    overflow = index["overflow"]
    enrichable = [rec for rec in survivors if rec.relpath not in overflow]
    today = time.strftime("%Y-%m-%d")
    enriched = 0
    for rec in enrichable:
        if rec.category == "preference" and rec.relpath in was_indexed:
            ok = enrich_metadata(rec, folder, status="verified",
                                 basis="in-index", checked=today)
        else:
            ok = enrich_metadata(rec, folder)
        if ok:
            enriched += 1

    gone = sorted(stale | overflow)
    for rp in gone:
        (folder / rp).unlink()

    fact_candidates = [rec for rec in survivors if rec.category == "fact"]
    verified = sum(1 for rec in candidates
                   if rec.status == "verified" and rec.category != "preference")
    return {
        "label": label_dir.name,
        "snapshot_files": len(snap_files),
        "archived": len(gone),
        "stale": len(stale),
        "overflow": len(overflow),
        "overflow_files": sorted(overflow),
        "enriched": enriched,
        "fact_candidates": len(fact_candidates),
        "max_lines": max_lines,
        "index_entries": len(index["kept"]),
        "index_routes": index["routes"],
        "routes_cut": index["routes_cut"],
        "verified": verified,
    }


def cmd_apply(args):
    try:
        stats = run_apply(Path(args.dir), args.max_lines,
                          allow_claude=args.allow_claude_projects)
    except Refused as exc:
        refuse(str(exc))
    label = stats["label"]
    print(f"Снимок: .archive/{label} ({stats['snapshot_files']} файлов, MANIFEST.json)")
    print(f"В архив: {stats['archived']} записей "
          f"(stale {stats['stale']}, сверх предела {stats['overflow']})")
    print(f"metadata дополнено: {stats['enriched']} записей")
    print(f"Кандидаты в gbrain (fact, помечены, не перенесены): "
          f"{stats['fact_candidates']}")
    print_index_summary(stats)
    print(f"Откат: memclean.py restore --dir <папка> {label}")


class RestoreError(Refused):
    """Откат по снимку невозможен; сообщение — причина (для refuse и отчётов)."""


def restore_folder(folder: Path, label: str, allow_claude: bool = False) -> dict:
    """Вернуть папку к состоянию снимка побайтово — тот же код для CLI restore
    и для автоматического отката memmigrate.

    Отказы (нет папки или снимка, недопустимая метка, настоящая память без
    разрешения, снимок повреждён) — RestoreError до первой записи в папку.
    Файлы, изменённые после снимка (например, индекс, дописанный после apply),
    и файлы, которых в снимке не было (их создал apply — как минимум MEMORY.md,
    когда индекса не было), сначала сохраняются рядом
    (.archive/<метка>-pre-restore-<время>): откат ничего не затирает и не
    оставляет молча — изменённые возвращаются к версии снимка, созданные
    снимаются из живой папки. Файл, содержимого которого нет ни в снимке, ни
    в сохранённой копии (его изменили во время отката), не трогается. Затем
    сверяется итог: живая папка (вне .archive) должна побайтно совпасть со
    снимком. Возвращает {"files": число файлов снимка, "kept_dir": каталог сохранённых файлов или None,
    "kept_files": их число, "verified": сверка сошлась, "verify_error":
    причина расхождения или None}."""
    folder = Path(folder)
    if not folder.is_dir():
        raise RestoreError(f"папка не найдена: {folder}")
    if is_claude_projects_memory(folder) and not allow_claude:
        raise RestoreError(
            "папка похожа на настоящую память Claude (.claude/projects); "
            "для restore по ней нужен явный --allow-claude-projects")
    if not label or "/" in label or "\\" in label or label in (".", ".."):
        raise RestoreError(f"недопустимая метка: {label!r}")
    label_dir = folder / ".archive" / label
    manifest_path = label_dir / "MANIFEST.json"
    if not manifest_path.is_file():
        raise RestoreError(f"снимок не найден: {label_dir}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise RestoreError(f"снимок повреждён, откат отменён: "
                           f"MANIFEST.json не читается ({exc})") from exc
    files = manifest.get("files", {}) if isinstance(manifest, dict) else {}
    if not files:
        raise RestoreError(f"снимок пуст: {label_dir}")
    for rp, digest in files.items():  # обратное чтение до первой записи
        src = label_dir / rp
        if not src.is_file() or sha256_of(src) != digest:
            raise RestoreError(f"снимок повреждён, откат отменён: {rp}")
    # Файлы, изменённые после снимка (например, индекс, дописанный после apply),
    # сначала сохраняются рядом: откат ничего не затирает молча.
    changed = [rp for rp, digest in files.items()
               if (folder / rp).is_file() and sha256_of(folder / rp) != digest]
    # Файлы, которых не было в снимке (создал apply — как минимум MEMORY.md,
    # когда индекса не было): тоже сохраняются рядом, затем снимаются из живой
    # папки — иначе откат оставит папку не в состоянии снимка.
    created = [rp for rp in iter_relpaths(folder) if rp not in files]
    keep_dir = None
    kept_digest = {}   # relpath → sha сохранённой рядом версии
    if changed or created:
        keep_dir = folder / ".archive" / f"{label}-pre-restore-{time.strftime('%Y%m%d-%H%M%S')}"
        suffix = 1
        while keep_dir.exists():
            suffix += 1
            keep_dir = keep_dir.with_name(f"{keep_dir.name.split('~')[0]}~{suffix}")
        for rp in changed + created:
            kept = keep_dir / rp
            kept.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(folder / rp, kept)
            kept_digest[rp] = sha256_of(kept)
            if kept_digest[rp] != sha256_of(folder / rp):
                raise RestoreError(
                    f"не удалось сохранить текущую версию, откат отменён: {rp}")

    def saved_or_snapshot(rp, digest):
        """Текущий файл можно затереть или снять, только если его содержимое
        уже есть в снимке или в сохранённой рядом копии. Файл, изменённый
        после сохранения (другой писатель, #639), пропускается, и сверка ниже
        покажет его в verify_error. Блокировки нет: остаётся короткое окно
        между этой проверкой и записью."""
        try:
            now = sha256_of(folder / rp)
        except FileNotFoundError:
            return True
        return now == digest or now == kept_digest.get(rp)

    for rp, digest in files.items():
        dst = folder / rp
        if not saved_or_snapshot(rp, digest):
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(label_dir / rp, dst)
    for rp in created:
        if saved_or_snapshot(rp, None):
            (folder / rp).unlink(missing_ok=True)
    # Сверка результата: живая папка (вне .archive) побайтно равна снимку;
    # расхождение не молчит — причина уходит в отчёт и сводку.
    live = {rp: sha256_of(folder / rp) for rp in iter_relpaths(folder)}
    verify_error = None
    if live != files:

        def clip(items):
            shown = ", ".join(items[:5])
            return shown + (", …" if len(items) > 5 else "")

        parts = []
        missing = sorted(set(files) - set(live))
        extra = sorted(set(live) - set(files))
        altered = sorted(rp for rp in set(files) & set(live)
                         if live[rp] != files[rp])
        if missing:
            parts.append("не восстановлены: " + clip(missing))
        if extra:
            parts.append("остались не из снимка: " + clip(extra))
        if altered:
            parts.append("не совпали: " + clip(altered))
        verify_error = ("после restore папка не совпала со снимком побайтно ("
                        + "; ".join(parts) + ")")
    return {"files": len(files),
            "kept_dir": keep_dir.name if keep_dir is not None else None,
            "kept_files": len(changed) + len(created),
            "verified": verify_error is None,
            "verify_error": verify_error}


def cmd_restore(args):
    try:
        res = restore_folder(Path(args.dir), args.label,
                             allow_claude=args.allow_claude_projects)
    except Refused as exc:
        refuse(str(exc))
    print(f"Восстановлено {res['files']} файлов из снимка {args.label}")
    if res["kept_dir"] is not None:
        print(f"Текущие версии {res['kept_files']} файлов (изменённых и "
              f"созданных после снимка) сохранены: .archive/{res['kept_dir']}")
    if not res["verified"]:
        # Папка не совпала со снимком (например, файл пропущен из-за другого
        # писателя, #639): код 1, чтобы обёртка по коду возврата это увидела.
        print(f"Внимание: {res['verify_error']}", file=sys.stderr)
        sys.exit(1)


# --------------------------------------------------------------- fix-status

def _fix_hypothesis_text(text: str, checked_on: str):
    """Текст записи для fix-status: в блоке metadata «status: hypothesis»
    становится «status: verified», рядом появляются (или исправляются)
    status_basis: in-index и checked: <дата>. None — ожидаемых строк шапки
    нет: такая запись не исправляется, а попадает в отчёт (skipped)."""
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    close = None
    for i, ln in enumerate(lines):
        if i > 0 and ln.strip() == "---":
            close = i
            break
    if close is None:
        return None
    meta_idx = None
    for i in range(1, close):
        if re.match(r"^metadata:\s*$", lines[i]):
            meta_idx = i
            break
    if meta_idx is None:
        return None
    block_end = meta_idx + 1
    while block_end < close and lines[block_end][:1] in (" ", "\t"):
        block_end += 1
    status_i = basis_i = checked_i = None
    for i in range(meta_idx + 1, block_end):
        m = re.match(r"^\s+status:\s*(.*)$", lines[i])
        if status_i is None and m and _clean(m.group(1)) == "hypothesis":
            status_i = i
            continue
        if basis_i is None and re.match(r"^\s+status_basis:", lines[i]):
            basis_i = i
            continue
        m = re.match(r"^\s+checked:\s*(.*)$", lines[i])
        if m and _clean(m.group(1)):
            return None  # непустой checked — исправлению не подлежит
        if checked_i is None and m:
            checked_i = i
    if status_i is None:
        return None
    indent = re.match(r"(\s+)", lines[status_i]).group(1)
    # точечные замены по исходным индексам…
    if checked_i is not None:
        indent_c = re.match(r"(\s+)", lines[checked_i]).group(1)
        lines[checked_i] = f"{indent_c}checked: {checked_on}{eol}"
    if basis_i is not None:
        indent_b = re.match(r"(\s+)", lines[basis_i]).group(1)
        lines[basis_i] = f"{indent_b}status_basis: in-index{eol}"
    lines[status_i] = f"{indent}status: verified{eol}"
    # …затем вставки недостающих строк снизу вверх: индексы не съезжают,
    # block_end не даёт строке уехать за закрывающий ---
    if checked_i is None:
        at = (basis_i if basis_i is not None else status_i + 1) + 1
        lines.insert(min(at, block_end), f"{indent}checked: {checked_on}{eol}")
    if basis_i is None:
        lines.insert(min(status_i + 1, block_end),
                     f"{indent}status_basis: in-index{eol}")
    return "".join(lines)


def run_fix_status(folder: Path, allow_claude: bool = False,
                   dry_run: bool = False) -> dict:
    """Для уже убранных папок — правило #199 задним числом: предпочтение
    (user/feedback), на которое ссылается ТЕКУЩИЙ MEMORY.md, со статусом
    hypothesis и пустым checked переписывается на verified/in-index с датой
    сегодня. Записи вне индекса, факты, записи с непустым checked или иным
    статусом не трогаются. Все новые тексты готовятся и проверяются до снимка;
    перед первой правкой — снимок папки в .archive/<метка>-fix-status
    (откат — restore), после снимка остаются только записи файлов. Отказы до
    первой мутации — Refused; dry-run — только список, папка не меняется."""
    folder = Path(folder)
    if not folder.is_dir():
        raise Refused(f"папка не найдена: {folder}")
    if is_claude_projects_memory(folder) and not allow_claude:
        raise Refused("папка похожа на настоящую память Claude (.claude/projects); "
                      "для fix-status по ней нужен явный --allow-claude-projects")
    today = time.strftime("%Y-%m-%d")
    was_indexed = indexed_relpaths(folder)
    plan, skipped = [], []
    for rp, rec in sorted(load_records(folder).items()):
        if not (rec.category == "preference" and rec.status == "hypothesis"
                and not rec.checked and rp in was_indexed):
            continue
        new_text = _fix_hypothesis_text(rec.text or "", today)
        ok = False
        if new_text is not None:  # проверка до снимка: правка даёт нужную шапку
            top, meta, _ = parse_fields(parse_frontmatter(new_text))
            ok = (meta.get("status") == "verified"
                  and meta.get("status_basis") == "in-index"
                  and meta.get("checked") == today)
        if ok:
            plan.append((rp, new_text))
        else:
            skipped.append(rp)
    if dry_run:
        return {"dry_run": True, "fixable": [rp for rp, _ in plan],
                "skipped": skipped, "checked_on": today}
    if not plan:
        return {"label": None, "fixed": [], "skipped": skipped,
                "snapshot_files": 0, "checked_on": today}
    archive_root = folder / ".archive"
    if archive_root.exists() and not archive_root.is_dir():
        raise Refused(f"снимок невозможен: {archive_root} существует и не каталог")
    label = time.strftime("%Y%m%d-%H%M%S") + "-fix-status"
    label_dir = archive_root / label
    suffix = 1
    while label_dir.exists():  # не перезаписывать чужой снимок
        suffix += 1
        label_dir = archive_root / f"{label}-{suffix}"
        if suffix > 100:
            raise Refused(f"не могу подобрать свободную метку снимка: {label}-*")
    try:
        archive_root.mkdir(parents=True, exist_ok=True)
        snap_files = write_snapshot(folder, label_dir)
    except Exception as exc:  # без снимка изменений не будет
        raise Refused(f"снимок не создан, папка не менялась: {exc}") from exc
    for rp, new_text in plan:
        write_text_atomic(folder / rp, new_text)
        check = Record(folder, rp)  # обратное чтение каждой правки
        if (check.status != "verified"
                or check.meta.get("status_basis") != "in-index"
                or check.checked != today):
            raise RuntimeError(f"fix-status: правка не подтвердилась: {rp}")
    return {"label": label_dir.name, "fixed": [rp for rp, _ in plan],
            "skipped": skipped, "snapshot_files": len(snap_files),
            "checked_on": today}


def cmd_fix_status(args):
    try:
        res = run_fix_status(Path(args.dir),
                             allow_claude=args.allow_claude_projects,
                             dry_run=args.dry_run)
    except Refused as exc:
        refuse(str(exc))
    if res["skipped"]:
        print("Не исправлены (ожидаемых строк шапки нет): "
              + ", ".join(res["skipped"]), file=sys.stderr)
    if res.get("dry_run"):
        print(f"Получили бы verified/in-index: {len(res['fixable'])} "
              f"(dry-run, ничего не написано)")
        for rp in res["fixable"]:
            print(f"  - {rp}")
        return
    print(f"Исправлено записей: {len(res['fixed'])}")
    for rp in res["fixed"]:
        print(f"  - {rp}")
    if res.get("label"):
        print(f"Снимок: .archive/{res['label']} "
              f"({res['snapshot_files']} файлов, MANIFEST.json)")
        print(f"Откат: memclean.py restore --dir <папка> {res['label']}")


# --------------------------------------------------------------- CLI

def cmd_scan(args):
    folder = Path(args.dir)
    if not folder.is_dir():
        refuse(f"папка не найдена: {folder}")
    report = scan(folder)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print_summary(report)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="memclean",
        description="Держит локальную память Claude малой и точной. "
                    "Ничего не удаляет — только архив.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="только чтение: отчёт о папке памяти")
    p_scan.add_argument("--dir", required=True)
    p_scan.add_argument("--json", action="store_true",
                        help="полный отчёт JSON вместо краткой сводки")
    p_scan.set_defaults(func=cmd_scan)

    p_apply = sub.add_parser("apply", help="снимок, архивация stale/лишних, "
                                           "пересборка индекса")
    p_apply.add_argument("--dir", required=True)
    p_apply.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES,
                         help="предел строк-записей индекса (по умолчанию 60)")
    p_apply.add_argument("--allow-claude-projects", action="store_true",
                         help="разрешить apply по настоящей памяти "
                              ".claude/projects")
    p_apply.set_defaults(func=cmd_apply)

    p_restore = sub.add_parser("restore", help="вернуть папку из снимка")
    p_restore.add_argument("--dir", required=True)
    p_restore.add_argument("label", help="метка снимка в .archive/")
    p_restore.add_argument("--allow-claude-projects", action="store_true",
                           help="разрешить restore по настоящей памяти")
    p_restore.set_defaults(func=cmd_restore)

    p_fix = sub.add_parser("fix-status",
                           help="индексное предпочтение hypothesis → "
                                "verified/in-index (уже убранные папки)")
    p_fix.add_argument("--dir", required=True)
    p_fix.add_argument("--allow-claude-projects", action="store_true",
                       help="разрешить fix-status по настоящей памяти")
    p_fix.add_argument("--dry-run", action="store_true",
                       help="только список, ничего не писать и не снимать")
    p_fix.set_defaults(func=cmd_fix_status)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
