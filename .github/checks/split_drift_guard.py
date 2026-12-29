#!/usr/bin/env python3
"""Повседневный гейт разделения репозиториев (canon/guards, ~6с).

Проверяет инварианты SCHEME=snapshot на текущем индексе tracked-файлов без
требования переподписывать blob40/candidate.json на каждую правку уже открытого
файла (в отличие от первичного аудита `tools/repo-split/audit.py`):
  1. Строгий разбор `.github/repo-split.conf` (LF-only, только известные ключи,
     без симлинков/сабмодулей, дубликаты dst проверяются ДО EXCLUDE, EXCLUDE
     рекурсивен и применяется только к публичному пути, как в `export.sh`) и
     `.github/repo-split.decisions` (`audit.parse_decisions`).
  2. Каждый tracked-файл относится ровно к одной стороне: либо публичный
     (`INCLUDE` минус `EXCLUDE`), либо покрыт правилом `private` с причиной
     (включая проверку назначения при ремаппинге `src:dst`, как в `audit.py`).
     Конфликт или неразмеченный новый файл — отказ (rc=1).
  3. Метрика закрытой доли без округления (`private_count * 100 <= total * max_private_pct`):
     по умолчанию рекомендательная (предупреждение `::warning`, `rc=0`), с флагом
     `--strict-max-private-pct` — жёсткий отказ (`rc=1`).
  4. Граница Python-импортов: открытый `.py`-файл (учитывая и `src`, и `pub_path`
     при ремаппинге) не импортирует приватный модуль без принятой пары
     `(public_path, private_path)` из `depends` в `.github/repo-split.decisions`.
"""
from __future__ import annotations

import argparse
import importlib.util
import posixpath
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ALLOWED_CONF_KEYS = frozenset({
    "PUBLIC_REPO", "SCHEME", "PREFIX", "INCLUDE", "EXCLUDE", "ADOPT", "BRANCH",
    "DENY_PATHS_EXTRA",  # читает только export.sh
})
LOW_ROOM = 5  # предупреждать заранее, пока потолок ещё не остановил чужой PR
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9._/\-]+$")


def _load_audit(root: Path):
    audit_path = root / "tools" / "repo-split" / "audit.py"
    if not audit_path.is_file():
        audit_path = ROOT / "tools" / "repo-split" / "audit.py"
    spec = importlib.util.spec_from_file_location("repo_split_audit_guard", audit_path)
    if not spec or not spec.loader:
        raise RuntimeError(f"не удалось загрузить {audit_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tracked_modes(git_repo: Path, *, rev: str | None = None) -> dict[str, str]:
    """Вернуть словарь `path -> git_mode` для индекса (stage 0) или точного коммита `rev`."""
    if rev is None:
        cmd = ["git", "-C", str(git_repo), "ls-files", "-s", "-z"]
    else:
        cmd = ["git", "-C", str(git_repo), "ls-tree", "-r", "-z", rev]
    proc = subprocess.run(cmd, check=False, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[2:])} failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    modes: dict[str, str] = {}
    for rec in proc.stdout.split(b"\0"):
        if not rec:
            continue
        meta, raw_path = rec.split(b"\t", 1)
        mode = meta.decode("ascii").split(" ", 1)[0]
        path = raw_path.decode("utf-8", "surrogateescape")
        modes[path] = mode
    return modes


def _bad_relpath(raw: str) -> bool:
    if not raw or raw != raw.strip() or raw.startswith("/") or raw.endswith("/"):
        return True
    if ":" in raw or "\r" in raw or "\0" in raw or not _SAFE_PATH_RE.fullmatch(raw):
        return True
    parts = raw.split("/")
    return any(part in ("", ".", "..", ".git") for part in parts)


def parse_snapshot_conf(raw_bytes: bytes, tracked_modes: dict[str, str]) -> tuple[dict[str, str], str]:
    """Строгий raw-LF разбор `.github/repo-split.conf` → `(public_path -> src_path, prefix)`."""
    if b"\r" in raw_bytes or b"\0" in raw_bytes:
        raise ValueError("repo-split.conf содержит CR или NUL")
    text = raw_bytes.decode("utf-8")
    scheme = ""
    prefix = ""
    includes: list[tuple[str, str]] = []
    excludes: list[str] = []
    for lineno, line in enumerate(text.split("\n"), 1):
        if not line or line.startswith("#"):
            continue
        if line != line.rstrip(" \t"):
            raise ValueError(f"repo-split.conf:{lineno}: хвостовые пробелы запрещены")
        if "=" not in line:
            raise ValueError(f"repo-split.conf:{lineno}: ожидается KEY=VALUE")
        key, val = line.split("=", 1)
        if key not in ALLOWED_CONF_KEYS:
            raise ValueError(f"repo-split.conf:{lineno}: неизвестный ключ {key!r}")
        if key == "SCHEME":
            scheme = val
        elif key == "PREFIX":
            prefix = val
        elif key == "INCLUDE":
            if not val:
                raise ValueError(f"repo-split.conf:{lineno}: пустой INCLUDE")
            src, dst = val.split(":", 1) if ":" in val else (val, val)
            if _bad_relpath(src) or _bad_relpath(dst):
                raise ValueError(f"repo-split.conf:{lineno}: некорректный путь в INCLUDE={val}")
            includes.append((src, dst))
        elif key == "EXCLUDE":
            if _bad_relpath(val):
                raise ValueError(f"repo-split.conf:{lineno}: некорректный путь в EXCLUDE={val}")
            excludes.append(val)
    if scheme != "snapshot":
        raise ValueError(f"ожидается SCHEME=snapshot, получено {scheme!r}")
    if prefix != "." and _bad_relpath(prefix):
        raise ValueError(f"некорректный PREFIX={prefix!r}")
    if not includes:
        raise ValueError("repo-split.conf не содержит ни одного INCLUDE")

    tracked = sorted(tracked_modes)
    raw_public_map: dict[str, str] = {}
    raw_public_dirs: set[str] = set()
    for src, dst in includes:
        full_src = src if prefix == "." else posixpath.join(prefix, src)
        matched = [
            f for f in tracked
            if f == full_src or f.startswith(full_src + "/")
        ]
        if not matched:
            raise ValueError(f"INCLUDE={src} не совпал ни с одним tracked-файлом")
        for f in matched:
            mode = tracked_modes[f]
            if mode not in ("100644", "100755"):
                raise ValueError(f"неподдерживаемый тип записи {mode} в INCLUDE: {f}")
            rel_sub = f[len(full_src):].lstrip("/")
            pub = dst if not rel_sub else posixpath.join(dst, rel_sub)
            # Дубликаты и конфликты файл/каталог проверяются ДО EXCLUDE — как в export.sh.
            if pub in raw_public_map or pub in raw_public_dirs:
                raise ValueError(f"дубликат или конфликт целевого публичного пути {pub}")
            parts = pub.split("/")
            ancestors = ["/".join(parts[:i]) for i in range(1, len(parts))]
            for anc in ancestors:
                if anc in raw_public_map:
                    raise ValueError(f"конфликт файл/каталог для публичного пути {pub} (занят {anc})")
            raw_public_map[pub] = f
            raw_public_dirs.update(ancestors)

    # EXCLUDE применяется рекурсивно и ТОЛЬКО по публичному пути — как в export.sh:191-198.
    public_map = {
        pub: src
        for pub, src in raw_public_map.items()
        if not any(pub == ex or pub.startswith(ex + "/") for ex in excludes)
    }
    return public_map, prefix


def check_repo(
    root: Path,
    *,
    max_private_pct: int = 10,
    strict_max_private_pct: bool = False,
    git_repo: Path | None = None,
    rev: str | None = None,
) -> tuple[int, dict]:
    conf_path = root / ".github" / "repo-split.conf"
    decisions_path = root / ".github" / "repo-split.decisions"
    if not conf_path.is_file():
        raise ValueError(f"отсутствует {conf_path}")
    if not decisions_path.is_file():
        raise ValueError(f"отсутствует {decisions_path}")

    tracked_modes = _tracked_modes(git_repo or root, rev=rev)
    tracked_list = sorted(tracked_modes)
    tracked = set(tracked_list)
    if not tracked:
        raise ValueError("пустое дерево tracked-файлов")

    public_map, prefix = parse_snapshot_conf(conf_path.read_bytes(), tracked_modes)
    audit = _load_audit(root)
    dec_raw = decisions_path.read_bytes()
    if b"\r" in dec_raw or b"\0" in dec_raw:
        raise ValueError("repo-split.decisions содержит CR или NUL")
    private_rules, _public_dec, accepted_depends = audit.parse_decisions(dec_raw.decode("utf-8"))

    accepted_dep_pairs = {(pub_p, priv_p) for pub_p, _blob, priv_p in accepted_depends}

    pub_src = set(public_map.values())
    private_files = tracked - pub_src

    findings: list[dict] = []
    warnings: list[dict] = []

    # 1. Конфликты и неразмеченные файлы: проверяем и источник, и публичное назначение
    #    (с узким исключением audit.py:641-652, когда публичная копия занимает путь
    #    существующего закрытого оригинала).
    for path in tracked_list:
        rule = audit.covered(path, private_rules)
        in_pub = path in pub_src
        if in_pub and rule is not None:
            findings.append({"check": "conflict", "path": path, "rule": rule})
        elif not in_pub and rule is None:
            findings.append({"check": "unclassified", "path": path})

    for pub_path, src in sorted(public_map.items()):
        if pub_path == src:
            continue
        # Точно как в audit.py:648-650: исключается только точное файловое правило
        # для заменяемого закрытого оригинала при PREFIX=. (правило каталога — конфликт).
        replaces = prefix == "." and pub_path in tracked
        rules = [r for r in private_rules if not (replaces and r == pub_path)]
        dst_rule = audit.covered(pub_path, rules)
        if dst_rule is not None:
            findings.append({"check": "conflict", "path": pub_path, "rule": dst_rule})

    # 2. Точный целочисленный порог приватной доли (без округления): по умолчанию
    #    рекомендательная метрика, с --strict-max-private-pct — блокирующая проверка.
    if len(private_files) * 100 > len(tracked) * max_private_pct:
        oversized_item = {
            "check": "oversized",
            "private": len(private_files),
            "total": len(tracked),
            "max_private_pct": max_private_pct,
        }
        if strict_max_private_pct:
            findings.append(oversized_item)
        else:
            warnings.append(oversized_item)

    # 3. Граница Python-импортов: проверяем все открытые .py (учитывая и src, и pub_path).
    for pub_path, src in sorted(public_map.items()):
        if not (src.endswith(".py") or pub_path.endswith(".py")):
            continue
        p = root / src
        if not p.is_file() or p.is_symlink():
            continue
        data = p.read_bytes()
        if b"\0" in data[:8000]:
            continue
        text = data.decode("utf-8", "replace")
        bad_refs: set[str] = set()
        import_contexts = {src, pub_path}
        mods: set[str] = set()
        for ctx_path in import_contexts:
            mods |= audit.py_imports(text, ctx_path)
        for mod in mods:
            for target in audit.module_files(mod, tracked, prefix) & private_files:
                if target != src and (pub_path, target) not in accepted_dep_pairs:
                    bad_refs.add(target)
        if bad_refs:
            findings.append({
                "check": "private_import",
                "path": src,
                "public_path": pub_path,
                "private": sorted(bad_refs),
            })

    summary = {
        "total": len(tracked),
        "public": len(pub_src),
        "private": len(private_files),
        "private_pct": round(100.0 * len(private_files) / len(tracked), 2),
        # Сколько ещё закрытых файлов можно добавить: (private + n) * 100 <= (total + n) * max.
        # None — предела нет (потолок 100%).
        "room": None if max_private_pct >= 100 else max(
            0, (len(tracked) * max_private_pct - len(private_files) * 100) // (100 - max_private_pct)),
        "findings": findings,
        "warnings": warnings,
    }
    return (1 if findings else 0), summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", type=Path, default=ROOT)
    ap.add_argument("--git-repo", type=Path, default=None)
    ap.add_argument("--rev", default=None)
    ap.add_argument("--max-private-pct", type=int, default=10)
    ap.add_argument(
        "--strict-max-private-pct",
        action="store_true",
        default=False,
        help="Считать превышение --max-private-pct ошибкой (rc=1), а не предупреждением-метрикой.",
    )
    args = ap.parse_args(argv)
    try:
        rc, summary = check_repo(
            args.repo,
            max_private_pct=args.max_private_pct,
            strict_max_private_pct=args.strict_max_private_pct,
            git_repo=args.git_repo,
            rev=args.rev,
        )
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) and exc.code != 0 else 2
    except Exception as exc:
        print(f"split-drift-guard: ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    if rc == 0:
        print(
            f"split-drift-guard: ок — {summary['public']} открытых, "
            f"{summary['private']}/{summary['total']} ({summary['private_pct']}%) приватных, "
            f"запас закрытых файлов: {'без предела' if summary['room'] is None else summary['room']}, нарушений границы нет"
        )
        for item in summary["warnings"]:
            if item["check"] == "oversized":
                print(
                    "::warning title=split-drift-guard::приватных файлов "
                    f"{item['private']}/{item['total']} ({summary['private_pct']}% > {item['max_private_pct']}%): "
                    "порог рекомендательный; не открывай приватные файлы ради процента"
                )
        if not summary["warnings"] and summary["room"] is not None and summary["room"] <= LOW_ROOM:
            print(
                "::warning title=split-drift-guard::до рекомендательного порога закрытой доли осталось файлов: "
                f"{summary['room']}. Проверь, нужно ли открывать переносимое; приватные файлы ради процента не открывай"
            )
        return 0

    for item in summary["warnings"]:
        if item["check"] == "oversized":
            print(
                "::warning title=split-drift-guard::приватных файлов "
                f"{item['private']}/{item['total']} ({summary['private_pct']}% > {item['max_private_pct']}%): "
                "порог рекомендательный; не открывай приватные файлы ради процента"
            )

    for item in summary["findings"]:
        chk = item["check"]
        if chk == "unclassified":
            print(
                f"split-drift-guard: [unclassified] {item['path']} — новый файл не размечен: "
                "добавь INCLUDE=<путь> в .github/repo-split.conf (открытый по умолчанию) "
                "или строку private\\t<путь>\\t<причина> в .github/repo-split.decisions",
                file=sys.stderr,
            )
        elif chk == "conflict":
            print(
                f"split-drift-guard: [conflict] {item['path']} одновременно в INCLUDE и под правилом private ({item['rule']})",
                file=sys.stderr,
            )
        elif chk == "oversized":
            print(
                f"split-drift-guard: [oversized] приватных файлов {item['private']}/{item['total']} "
                f"(> {item['max_private_pct']}%, строгое целое сравнение)",
                file=sys.stderr,
            )
        elif chk == "private_import":
            print(
                f"split-drift-guard: [private_import] открытый файл {item['path']} ({item['public_path']}) "
                "импортирует приватные модули: " + ", ".join(item["private"]),
                file=sys.stderr,
            )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
