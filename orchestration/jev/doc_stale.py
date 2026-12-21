"""Устаревшая документация: секция .md -> «противоречит ли недавним коммитам?».

Наряд agents-jev-doc-stale (шаг 2): каждый *.md под корнями режется на секции
по заголовкам #..### (текст до первого заголовка — своя секция), секции короче
--min-chars (умолчание 200) пропускаются. doc_last_commit = git log -1
--format=%ci -- <file>; commits_since — subjects коммитов после этой даты в
репо файла, не больше 60 (--since заменяет точку отсчёта). Детерминированный
предфильтр ДО Jev: файл без commits_since (последний коммит новее всех в
репо либо вне git) — not_candidate, запроса нет. Один запрос на секцию
(state = один JSON {path, heading, section, doc_last_commit, commits_since}),
≤ 4 параллельно, как night. Недоступность Jev — fail-closed: ноль вердиктов,
degraded=true, rc 0. Ключ — из окружения OPENROUTER_API_KEY либо один re-exec
по --keyed (jev/keyed.py). Значения до HTTP маскирует client (mask.py), как у
всех адаптеров: ключа и текста .env в state нет.
"""
import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass

from . import client, keyed, rules

MAX_WORKERS = 4
MAX_COMMITS = 60


@dataclass
class Section:
    path: str
    line: int
    heading: str
    text: str


@dataclass
class Verdict:
    path: str
    line: int
    heading: str
    commit: str = ""  # первый subject из commits_since
    noul: float = 0.0
    stale: bool = False
    degraded: bool = False


def split_sections(text: str, min_chars: int) -> list:
    """[(line, heading, body)] по заголовкам #..###.

    Заголовок на первой строке — обычная секция со своим именем; секция
    "(preamble)" появляется только при непустом тексте до первого заголовка.
    """
    sections = []
    lines = text.splitlines()
    start, heading = 0, None
    for i, ln in enumerate(lines):
        depth = len(ln) - len(ln.lstrip("#"))
        if 1 <= depth <= 3 and ln.lstrip("#")[:1] == " ":
            body = "\n".join(lines[start:i])
            if body.strip() and len(body) >= min_chars:
                sections.append((start + 1, heading or "(preamble)", body))
            start, heading = i, ln.lstrip("#").strip()
    body = "\n".join(lines[start:])
    if body.strip() and len(body) >= min_chars:
        sections.append((start + 1, heading or "(preamble)", body))
    return sections


def _git(args: list, cwd: str) -> str:
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                              text=True, check=False, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout


def _repo_of(path: str):
    """(repo_root, rel_path) или None — файл вне git."""
    abs_path = os.path.abspath(path)
    top = _git(["rev-parse", "--show-toplevel"], os.path.dirname(abs_path)).strip()
    if not top:
        return None
    return top, os.path.relpath(abs_path, top)


def _history(repo_root: str, rel: str, start=None):
    """(doc_last_commit, commits_since) — даты %ci, строгое сравнение строк."""
    last = _git(["log", "-1", "--format=%ci", "--", rel], repo_root).strip()
    if not last:
        return None, []
    start = start or last
    subjects = []
    for row in _git(["log", "--format=%ci\t%s"], repo_root).splitlines():
        date, _, subject = row.partition("\t")
        if date.strip() > start:
            subjects.append(subject)
    return last, subjects[:MAX_COMMITS]


def collect_files(roots: list) -> list:
    """*.md под корнями; симлинк-каталоги (TruthSource) os.walk не спускает."""
    files = []
    for root in roots:
        if os.path.isfile(root):
            files.append(root)
        elif os.path.isdir(root):
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(d for d in dirnames if d != ".git")
                files.extend(os.path.join(dirpath, name)
                             for name in sorted(filenames) if name.endswith(".md"))
    return files


def scan(roots: list, *, since=None, min_chars: int = 200, backend=None):
    """(verdicts по noul desc, not_candidate, cost_usd, degraded).

    JevUnavailable — ноль вердиктов, degraded=True, стоимость 0.
    """
    not_candidate = 0
    jobs = []  # (Section, doc_last_commit, commits_since)
    for path in collect_files(roots):
        repo = _repo_of(path)
        if repo is None:
            not_candidate += 1
            continue
        repo_root, rel = repo
        last, subjects = _history(repo_root, rel, start=since)
        if not subjects:
            not_candidate += 1
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        for line, heading, body in split_sections(text, min_chars):
            jobs.append((Section(path, line, heading, body), last, subjects))
    if not jobs:
        return [], not_candidate, 0.0, False
    verdicts = [Verdict(path=s.path, line=s.line, heading=s.heading,
                        commit=subjects[0] if subjects else "")
                for s, _, subjects in jobs]

    def one(job):
        section, last, subjects = job
        state = json.dumps({"path": section.path, "heading": section.heading,
                            "section": section.text, "doc_last_commit": last,
                            "commits_since": subjects}, ensure_ascii=False)
        from . import registry
        answers, usage = registry.ask("doc_stale", state, rules.doc_stale_question(),
                                      backend=backend)
        return client.answer_value(answers, "doc_stale"), usage

    try:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            results = list(pool.map(one, jobs))
    except client.JevUnavailable as exc:
        from . import fallback
        return fallback.apply(
            "doc_stale", exc, not_candidate=not_candidate)

    cost_usd = 0.0
    for verdict, (noul, usage) in zip(verdicts, results):
        verdict.noul = noul
        verdict.stale = noul >= rules.DOC_STALE_THRESHOLD
        cost_usd += float(usage.get("cost", 0.0))
    verdicts.sort(key=lambda v: v.noul, reverse=True)
    return verdicts, not_candidate, cost_usd, False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roots", nargs="+", required=True,
                        help="каталоги или файлы *.md для разбора")
    parser.add_argument("--since", default=None,
                        help="git-дата: заменяет точку отсчёта commits_since")
    parser.add_argument("--min-chars", type=int, default=200,
                        help="секции короче — пропуск (умолчание 200)")
    parser.add_argument("--json", action="store_true",
                        help="список вердиктов одним JSON")
    parser.add_argument("--backend", choices=("real", "mock"), default=None,
                        help="real (умолчание, JEV_BACKEND=mock в окружении) или mock")
    parser.add_argument("--keyed", action="store_true",
                        help="нет ключа в окружении — один перезапуск под обёрткой ключа")
    args = parser.parse_args(argv)
    backend = args.backend or os.environ.get("JEV_BACKEND", "real")
    if args.keyed and backend == "real" and not keyed.has_key():
        proc = keyed.reexec_with_key(
            ["-m", "orchestration.jev.doc_stale",
             *[a for a in (argv if argv is not None else sys.argv[1:]) if a != "--keyed"]],
            timeout=600)
        if proc is not None:
            if proc.returncode == 0 and proc.stdout.strip():
                sys.stdout.write(proc.stdout)
                return 0
            reason = (f"обёртка ключа: rc {proc.returncode}" if proc.returncode != 0
                      else "ответ обёртки не JSON")
            print(f"doc_stale: {reason}, работаю без ключа", file=sys.stderr)

    verdicts, not_candidate, cost_usd, degraded = scan(
        args.roots, since=args.since, min_chars=args.min_chars, backend=backend)
    if args.json:
        print(json.dumps([asdict(v) for v in verdicts], ensure_ascii=False, indent=2))
        return 0
    for verdict in verdicts:
        print(f"{verdict.noul:.2f}  {verdict.path}:{verdict.line}  "
              f"{verdict.heading}  — {verdict.commit}")
    stale_count = sum(1 for verdict in verdicts if verdict.stale)
    print(f"doc_stale: {stale_count} stale of {len(verdicts)} sections "
          f"({not_candidate} not_candidate), ${cost_usd:.6f}, degraded={degraded}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
