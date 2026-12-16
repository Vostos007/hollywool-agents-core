#!/usr/bin/env python3
"""derived_check.py — производная копия равна закрытому оригиналу без разрешённых строк.

Схема B умеет публиковать файл под другим именем (INCLUDE=<закрытый>:<открытый>):
так держат открытую копию закрытого файла, например services.xml без импорта
returns.xml. Скрипт проверяет на ревизии, что копия не разошлась с оригиналом.
Код при выгрузке не выполняется: файлы читаются из git, не с диска. Формат
правил и коды выхода — в --help.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ENC = "utf-8"

FORMAT = """\
Формат правил (по умолчанию .github/repo-split.derive в корне репо; --rules,
относительный путь — от корня репо), поля через TAB:
  <копия>\t<оригинал>\t<регулярное выражение строк, которые разрешено убрать>\t<причина>
  <копия>\t<оригинал>\t<выражение>\t<строка-замена>\t<причина>
Пустые строки и строки с # в начале пропускаются. Выражение действует на строку
оригинала, только если совпало с ней целиком (re.fullmatch по строке без перевода
строки). Четыре поля: такая строка убирается. Пять полей: она заменяется строкой-
заменой как есть (например, импорт returns.xml → импорт returns-stub.xml).
Остальные строки оригинала должны побайтно равняться строкам копии.

Файлы и сами правила (относительный --rules) читаются из git на ревизии --rev
(по умолчанию HEAD: git cat-file blob), не с диска, чтобы проверять ровно коммит.

Коды выхода: 0 — всё совпадает; 1 — есть находки; 2 — ошибка правил или нет файла.
Вывод: по строке на находку и итог «derived <rev> rules=<N> ok=<N> drift=<N>».
"""


def enc(s: str) -> bytes:
    return s.encode(ENC, "surrogateescape")


def fail(msg: str) -> None:
    print(f"derived: {msg}", file=sys.stderr)
    raise SystemExit(2)


def git_out(repo: Path, *args: bytes) -> bytes:
    r = subprocess.run(["git", "-C", str(repo), *(a.decode(ENC, "surrogateescape") for a in args)],
                       capture_output=True)
    if r.returncode != 0:
        detail = r.stderr.decode(ENC, "replace").strip().splitlines()
        fail("git {}: {}".format(args[0].decode(), detail[-1] if detail else "ошибка без вывода"))
    return r.stdout


def outside_repo(p: bytes) -> str | None:
    if not p or p.startswith(b"/"):
        return "пустой или абсолютный путь вне репо"
    if b".." in p.split(b"/"):
        return "путь с .. вне репо"
    return None


def parse_rules(raw: bytes) -> list[tuple[bytes, bytes, "re.Pattern[bytes]", bytes | None]]:
    """Правила как (копия, оригинал, выражение, замена или None); причина нужна только человеку."""
    rules = []
    for n, line in enumerate(raw.split(b"\n"), 1):
        if not line.strip() or line.lstrip().startswith(b"#"):
            continue
        fields = line.split(b"\t")
        if len(fields) == 4:
            copy_b, orig_b, pat_b, reason_b = fields
            repl_b = None
        elif len(fields) == 5:
            copy_b, orig_b, pat_b, repl_b, reason_b = fields
        else:
            fail(f"правила, строка {n}: нужно 4 или 5 полей через TAB, найдено {len(fields)}")
        if not reason_b.decode(ENC, "replace").strip():
            fail(f"правила, строка {n}: пустая причина")
        try:
            pat = re.compile(pat_b)
        except re.error as e:
            fail(f"правила, строка {n}: неверное выражение {pat_b.decode(ENC, 'replace')!r}: {e}")
        for role, p in (("копия", copy_b), ("оригинал", orig_b)):
            bad = outside_repo(p)
            if bad:
                fail(f"правила, строка {n}: {role} {p.decode(ENC, 'replace')!r}: {bad}")
        rules.append((copy_b, orig_b, pat, repl_b))
    return rules


def blob_at(repo: Path, rev: bytes, path: bytes) -> bytes:
    return git_out(repo, b"cat-file", b"blob", rev + b":" + path)


def trunc(b: bytes) -> str:
    return b.decode(ENC, "replace")[:200]


LINE_RE = re.compile(rb"[^\n]*\n|[^\n]+\Z")


def chunks(data: bytes) -> list[bytes]:
    """Строки файла вместе со своим переводом строки: b"".join(chunks(d)) == d."""
    return LINE_RE.findall(data)


def check_rule(copy_b: bytes, orig_b: bytes, pat: "re.Pattern[bytes]", repl: bytes | None,
               orig_data: bytes, copy_data: bytes) -> str | None:
    """Описание первой разницы или None, если копия равна оригиналу без разрешённых правок.

    Ожидаемая копия собирается из байтов оригинала: каждая строка — со своим переводом
    строки; совпавшая с выражением целиком строка убирается вместе с ним или заменяется
    (перевод строки сохраняется). Затем сравнение побайтное, поэтому конец файла и любые
    байты вне строк сравниваются тоже."""
    expected: list[tuple[int, bytes]] = []
    for i, ch in enumerate(chunks(orig_data)):
        body, term = (ch[:-1], b"\n") if ch.endswith(b"\n") else (ch, b"")
        if pat.fullmatch(body) is None:
            expected.append((i, ch))
        elif repl is not None:
            expected.append((i, repl + term))
    if b"".join(ch for _, ch in expected) == copy_data:
        return None
    got = chunks(copy_data)
    diff = next((k for k in range(min(len(expected), len(got))) if expected[k][1] != got[k]),
                min(len(expected), len(got)))
    def show(ch: bytes) -> str:
        body = ch[:-1] if ch.endswith(b"\n") else ch
        return repr(trunc(body)) + ("" if ch.endswith(b"\n") else " <без перевода строки>")
    cnum, ctext = (str(diff + 1), show(got[diff])) if diff < len(got) else ("-", "<нет строки>")
    onum, otext = ((str(expected[diff][0] + 1), show(expected[diff][1]))
                   if diff < len(expected) else ("-", "<нет строки>"))
    copy_s, orig_s = copy_b.decode(ENC, "replace"), orig_b.decode(ENC, "replace")
    return f"drift {copy_s}:{cnum} != {orig_s}:{onum} | копия: {ctext} | оригинал: {otext}"


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Проверка производных копий схемы B: копия (INCLUDE=<закрытый>:<открытый>) "
                    "должна равняться закрытому оригиналу минус строки, разрешённые правилами.",
        epilog=FORMAT, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repo", help="корень закрытого репозитория")
    ap.add_argument("--rules", default=".github/repo-split.derive",
                    help="файл правил (по умолчанию .github/repo-split.derive; "
                         "относительный путь — от корня репо)")
    ap.add_argument("--rev", default="HEAD", help="ревизия для проверки (по умолчанию HEAD)")
    args = ap.parse_args()

    repo = Path(args.repo)
    rev = git_out(repo, b"rev-parse", b"--verify", enc(args.rev)).strip()
    rules_path = Path(args.rules)
    if rules_path.is_absolute():
        try:
            raw = rules_path.read_bytes()
        except OSError as e:
            fail(f"не читаю файл правил {rules_path}: {e}")
    else:
        bad = outside_repo(enc(args.rules))
        if bad:
            fail(f"--rules {args.rules!r}: {bad}")
        raw = blob_at(repo, rev, enc(args.rules))
    rules = parse_rules(raw)

    drift = 0
    for copy_b, orig_b, pat, repl in rules:
        finding = check_rule(copy_b, orig_b, pat, repl,
                             blob_at(repo, rev, orig_b), blob_at(repo, rev, copy_b))
        if finding:
            print(finding)
            drift += 1
    print(f"derived {rev.decode()} rules={len(rules)} ok={len(rules) - drift} drift={drift}")
    raise SystemExit(1 if drift else 0)


if __name__ == "__main__":
    main()
