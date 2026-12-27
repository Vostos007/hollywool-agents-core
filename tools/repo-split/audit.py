#!/usr/bin/env python3
"""repo-split audit: nothing is forgotten in a public/private split (SCHEME=snapshot).

    audit.py <repo> --rev <sha> [--report FILE] [--pending FILE]

Reads everything from the commit <rev> (never the working tree): the conf, the deny list, the
decisions journal and every file. The public set comes from `export.sh list`, the same code that
publishes. Exit 1 when any finding remains; the report holds paths and signal names, never the
matched text. Exit 2 on a configuration or tool error.

Checks (each finding names its check):
  unclassified   a file is neither public (INCLUDE) nor covered by a `private` rule
  unreviewed     a public file has no `public` decision for its exact blob: every public file is
                 read once by a reviewer (a regular expression cannot see "this is our server"),
                 and a change to the file asks again
  signal         a public file (or a file inside a public archive) shows a private marker that its
                 decision does not accept: keys, secret assignments, public IPv4, e-mail, phone,
                 IBAN, host paths, remote access, the repo's deny markers, the repo's domain
                 signals (below). Every file that is
                 not plain UTF-8 text carries `binary` (a scan cannot prove it clean): a reviewer
                 accepts that for the exact blob; archive members are scanned as a hint
  conflict       a public file is also covered by a `private` rule (the rule wins)
  depends        a public file references a private path, Python import, PHP class, Twig function/filter or XML import
  oversized      the private share is above --max-private (files), so too little is open

Informational lists in the report: `could_open` (private files with no signal, no private
reference and no rule other than a broad directory rule) and `tests_could_open` (private tests
whose Python import closure is public).

Decisions journal (REPO_SPLIT_DECISIONS, default .github/repo-split.decisions), tab-separated:
  private <TAB> <path or dir/> <TAB> <reason>
  public  <TAB> <path> <TAB> <blob sha> <TAB> <accepted signals, comma-separated or -> <TAB> <reason>

Optional domain signals (REPO_SPLIT_SIGNALS_PATH, default .github/repo-split.signals) are read
from the same commit <rev>: one `name<TAB>Python regex` per line, blank lines and `#` comments
skipped. Each matches `path + "\n" + content` (inside an archive: the member's name plus its
content) and is named `domain_<name>` in findings and decisions. A broken signals file is a
configuration error (exit 2); no file means no domain signals.

Known limitations of the depends check's literal-path tracking (coverage gaps the split review
accepts, not false paths; widening them is a separate decision): a PHP path through a value of
another file or an own function ($p = foreign(); require $p . '/x'), through an interpolated
string, an array element or a property, the right branch of `?:`/`??`, a class constant
(self::P, C::P), a constant under an alias (`use const`), the second and later constants of one `const`,
or a `.=` in a function written above the code that calls it; a Python path through a function
argument or result, a list, a dict, an attribute (self.root), %, format() or with_suffix(), a
variable or expression with more than 64 possible values (the known ones stay and the shortest
of the new ones fill the free slots), a suffix added to the same variable twice by one line (a loop), and
Path.cwd()/os.getcwd() (tests run them in a temporary directory: on our repos they gave only
false references).
"""
from __future__ import annotations

import argparse
import ast
import collections
import contextlib
import fnmatch
import functools
import hashlib
import io
import json
import math
import os
import posixpath
import re
import struct
import subprocess
import sys
import tarfile
import tempfile
import warnings
import zipfile

try:  # optional in some Python builds: checked in run(), a missing one is a tool error (exit 2)
    import bz2
    import gzip
    import lzma
    import zlib
    DECODERS_OK = True
except ImportError:  # pragma: no cover - depends on the interpreter build
    bz2 = gzip = lzma = zlib = None  # type: ignore[assignment]
    DECODERS_OK = False
from pathlib import Path, PurePosixPath
from typing import NoReturn

HERE = Path(__file__).resolve().parent
EXPORT = HERE / "export.sh"
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024  # unpacked bytes read from one archive, then "archive_too_big"
PATH_ROOT = "/\0repo"  # where the repo stands in a built path: a path above it is simply not under it
MAX_PATH_VALUE = 4096  # a tracked path value longer than this is unknown (None): chains stay bounded

SIGNALS = {
    "private_key": r"BEGIN [A-Z ]*PRIVATE KEY",
    "secret_assignment": r"(?i)\b[a-z0-9_]*(password|passwd|secret|token|api_?key|access_?key|private_?key)[a-z0-9_]*"
                         r"\s*[:=]\s*['\"]?[A-Za-z0-9+/_\-.]{12,}",
    "ipv4_public": r"(?<![\d.])(?!(?:10|127|0|255)\.)(?!192\.168\.)(?!172\.(?:1[6-9]|2\d|3[01])\.)"
                   r"(?!192\.0\.2\.|198\.51\.100\.|203\.0\.113\.)(?:\d{1,3}\.){3}\d{1,3}(?![\d.])",
    "email": r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@(?!(?:[A-Za-z0-9-]+\.)*(?:example\.(?:com|org|net)|invalid|test|localhost)\b)"
             r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}",
    "phone": r"(?<![\w+])\+\d{1,3}[ \-]?\(?\d{1,4}\)?(?:[ \-]?\d{2,4}){2,4}(?!\d)",
    "iban": r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}\b",
    "host_path": r"(?<![\w.])/(?:var/lib|srv|home|root|etc/(?:ssh|systemd|nginx|caddy|repo-split))/",
    "remote_access": r"\bssh\s+[\w.-]+@|\.ts\.net\b|\btailscale\b",
}


def fail(msg: str) -> NoReturn:
    """Configuration or tool error: exit 2, never 1 (1 means findings)."""
    print(f"audit: {msg}", file=sys.stderr)
    sys.exit(2)


def parse_domain_signals(text: str, source: str) -> dict[str, re.Pattern]:
    """Domain signals from the repo's signals file: one `name<TAB>Python regex` per line, blank
    lines and `#` comments skipped. Each becomes `domain_<name>`, matched against the file's path
    plus its content. Any broken line is a configuration error (exit 2)."""
    out: dict[str, re.Pattern] = {}
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip() or line.startswith("#"):
            continue
        f = line.split("\t")
        if len(f) != 2:
            fail(f"{source} line {n}: expected name<TAB>regex (exactly one TAB)")
        name, expr = f
        if not re.fullmatch(r"[a-z0-9_]+", name):
            fail(f"{source} line {n}: the name must be [a-z0-9_]+")
        if f"domain_{name}" in out:
            fail(f"{source} line {n}: a second signal named domain_{name}")
        try:
            rx = re.compile(expr)
        except re.error as e:
            fail(f"{source} line {n}: the expression does not compile: {e}")
        if rx.search(""):
            fail(f"{source} line {n}: the expression matches an empty string")
        out[f"domain_{name}"] = rx
    return out


# Objects exactly as stored: `git replace` must not swap a blob between the tree and the read.
GIT_ENV = {k: v for k, v in os.environ.items()
           if k not in ("GIT_REPLACE_REF_BASE", "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS",
                        "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS")}
GIT_ENV.update({"GIT_NO_REPLACE_OBJECTS": "1", "LC_ALL": "C"})


def gitb(repo: Path, *args: str) -> bytes:
    r = subprocess.run(["git", "-C", str(repo), *args], check=False, capture_output=True, env=GIT_ENV)
    if r.returncode != 0:
        fail(f"git {' '.join(args)}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def git(repo: Path, *args: str) -> str:
    return gitb(repo, *args).decode()


def tree(repo: Path, rev: str) -> dict[str, tuple[str, str]]:
    """path -> (mode, blob) for every entry of <rev>, links and submodules included."""
    out = {}
    for rec in gitb(repo, "ls-tree", "-r", "-z", "--full-tree", rev).split(b"\0"):
        if rec:
            meta, path = rec.split(b"\t", 1)
            mode, _type, sha = meta.decode().split(" ")
            out[path.decode("utf-8", "surrogateescape")] = (mode, sha)
    return out


def file_at(repo: Path, rev: str, path: str) -> bytes | None:
    """The blob at <rev>:<path>, None only when the tree has no such entry (read errors exit 2)."""
    out = gitb(repo, "--literal-pathspecs", "ls-tree", "-z", "--full-tree", rev, "--", path)
    entries = [e.split(b"\t", 1) for e in out.split(b"\0") if e]
    exact = [meta for meta, name in entries if name == path.encode("utf-8", "surrogateescape")]
    if not exact:
        if entries:  # the name is a directory (or "dir/"): its contents are not the file asked for
            fail(f"{path} at {rev} is not a file")
        return None
    kind, sha = exact[0].decode().split(" ")[1:3]
    if kind != "blob":
        fail(f"{path} at {rev} is not a file")
    return gitb(repo, "cat-file", "blob", sha)


def public_set(repo: Path, rev: str, conf: Path, deny: Path) -> tuple[dict[str, str], str]:
    """(public path -> private path, prefix), computed by export.sh (the code that publishes)."""
    with tempfile.TemporaryDirectory() as d:
        env = {**GIT_ENV, "REPO_SPLIT_CONF": str(conf), "REPO_SPLIT_DENY": str(deny)}
        r = subprocess.run([str(EXPORT), "list", rev, d], cwd=repo, env=env, check=False, capture_output=True)
        if r.returncode != 0:
            fail(f"export.sh list failed: {r.stderr.decode('utf-8', 'replace').strip()}")
        missing = [n for n in ("public", "map", "prefix") if not Path(d, n).is_file()]
        if missing:
            fail(f"export.sh list wrote no {', '.join(missing)}")
        kept = set(Path(d, "public").read_bytes().split(b"\0")) - {b""}
        pairs = Path(d, "map").read_bytes().split(b"\0")
        prefix = Path(d, "prefix").read_bytes().decode("utf-8", "surrogateescape")
    out = {}
    for pub, src in zip(pairs[0::2], pairs[1::2]):
        if pub in kept:
            rel = src.decode("utf-8", "surrogateescape")
            out[pub.decode("utf-8", "surrogateescape")] = rel if prefix == "." else f"{prefix}/{rel}"
    return out, prefix


def parse_decisions(text: str):
    """(private rules, public decisions, accepted dependencies). An accepted dependency
    `depends<TAB>public path<TAB>blob40<TAB>private path<TAB>reason` says a person read that exact
    blob and confirmed its reference to the private path works in the open repository (it names
    the public copy that replaces the private original, or is not a file read at all). It holds
    only for that blob: a changed file needs the decision again."""
    private_rules, public, depends = [], {}, set()
    # "\n" only: str.splitlines() also breaks on \x1c, \x1d, \x1e, \x85, \u2028 ..., which would turn
    # the tail of a comment into a live decision
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip() or line.startswith("#"):
            continue
        f = line.split("\t")
        if f[0] == "private" and len(f) == 3 and f[1] and f[2].strip():
            private_rules.append(f[1])
        elif (f[0] == "public" and len(f) == 5 and f[1] and re.fullmatch(r"[0-9a-f]{40}", f[2])
              and re.fullmatch(r"-|[a-z0-9_]+(,[a-z0-9_]+)*", f[3]) and f[4].strip()):
            if f[1] in public:
                fail(f"decisions line {n}: a second public decision for {f[1]}")
            public[f[1]] = (f[2], set() if f[3] == "-" else set(f[3].split(",")))
        elif (f[0] == "depends" and len(f) == 5 and f[1] and re.fullmatch(r"[0-9a-f]{40}", f[2])
              and f[3] and f[4].strip()):
            if (f[1], f[2], f[3]) in depends:
                fail(f"decisions line {n}: a second depends decision for {f[1]} -> {f[3]}")
            depends.add((f[1], f[2], f[3]))
        else:
            fail(f"decisions line {n}: not 'private<TAB>path<TAB>reason', "
                             "'public<TAB>path<TAB>blob<TAB>signals|-<TAB>reason' or "
                             "'depends<TAB>path<TAB>blob<TAB>private path<TAB>reason' (reason required)")
    return private_rules, public, depends


def covered(path: str, rules: list[str]) -> str | None:
    for r in rules:
        if path == r or (r.endswith("/") and path.startswith(r)):
            return r
    return None


def unpack(name: str, data: bytes, budget: list[int]):
    """(inner name, bytes) for an archive's members, recursively; raises ValueError if unreadable."""
    low = name.lower()
    if not data:
        raise ValueError("unreadable_archive")
    single = {".gz": gzip.GzipFile, ".bz2": bz2.BZ2File, ".xz": lzma.LZMAFile}
    for ext, opener in single.items():
        if low.endswith(ext) and not low.endswith(".tar" + ext):
            if budget[0] < 0:  # used up by an earlier member: as on read(negative), never read(-1) = all
                raise ValueError("unreadable_archive")
            with opener(fileobj=io.BytesIO(data)) if ext == ".gz" else opener(io.BytesIO(data)) as s:
                inner = s.read(budget[0] + 1)  # bounded: never more than the budget in memory
            budget[0] -= len(inner)
            if budget[0] < 0:
                raise ValueError("archive_too_big")
            yield name[: -len(ext)], inner
            return
    if data[:2] == b"\x1f\x8b" and not re.search(r"\.(tgz|tar\.gz)$", low):
        if budget[0] < 0:
            raise ValueError("unreadable_archive")
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as s:
            inner = s.read(budget[0] + 1)
        budget[0] -= len(inner)
        if budget[0] < 0:
            raise ValueError("archive_too_big")
        yield name, inner
        return
    if low.endswith(".zip") or data[:4] == b"PK\x03\x04" or zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for i in z.infolist():
                if i.flag_bits & 0x1:  # encrypted member: cannot be read without its password
                    raise ValueError("unreadable_archive")
                budget[0] -= i.file_size
                if budget[0] < 0:
                    raise ValueError("archive_too_big")
                yield f"{name}!{i.filename}", z.read(i)
        return
    if re.search(r"\.(tar|tgz|tar\.(gz|bz2|xz))$", low):
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            for m in t.getmembers():
                if m.isfile():
                    budget[0] -= m.size
                    if budget[0] < 0:
                        raise ValueError("archive_too_big")
                    member = t.extractfile(m)
                    if member is None:
                        raise ValueError("unreadable_archive")
                    yield f"{name}!{m.name}", member.read()


EMBEDDED = re.compile(rb"PK\x03\x04|PK\x05\x06|PK\x07\x08|\x1f\x8b\x08|BZh[1-9]1AY&SY|\xfd7zXZ\x00|7z\xbc\xaf\x27\x1c|Rar!\x1a\x07")
ARCHIVE = re.compile(r"\.(gz|bz2|xz|zip|tgz|tar|jar|whl|nupkg|apk|aab|ipa|docx|xlsx|pptx|odt)$", re.IGNORECASE)


@contextlib.contextmanager
def memory_file(data: bytes):
    """A path other programs can read while this process lives; nothing reaches the disk, so no
    signal or crash can leave a copy of the private deny list behind."""
    fd = os.memfd_create("repo-split")
    try:
        with open(fd, "wb", closefd=False) as handle:
            handle.write(data)
        yield Path(f"/proc/{os.getpid()}/fd/{fd}")
    finally:
        os.close(fd)


def deny_hit(deny: Path | None, data: bytes) -> bool:
    """The repo's deny markers, matched by grep -E exactly as export.sh does (POSIX ERE)."""
    if deny is None:
        return False
    r = subprocess.run(["grep", "-qaE", "-f", str(deny)], input=data, check=False, capture_output=True, env=GIT_ENV)
    if r.returncode not in (0, 1):
        fail(f"deny list: grep -E failed: {r.stderr.decode(errors='replace').strip()}")
    return r.returncode == 0


# What a damaged or unsupported archive raises. Anything else (MemoryError, a bug) is a tool
# error: it reaches run() and exits 2, never "unreadable_archive".
DECODER_ERRORS: tuple[type[BaseException], ...] = (
    ValueError, EOFError, OSError, zipfile.BadZipFile, zipfile.LargeZipFile, tarfile.TarError,
    NotImplementedError, struct.error,  # encrypted zip members are refused before reading
) + ((zlib.error, lzma.LZMAError) if DECODERS_OK else ())


def is_text(data: bytes) -> bool:
    """Plain UTF-8 text with no NUL and no embedded archive: the only content a scan can read whole."""
    if b"\0" in data or EMBEDDED.search(data):
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def signals_of(name: str, data: bytes, rx: dict[str, re.Pattern], budget: list[int],
               deny: Path | None = None, member: str | None = None) -> set[str]:
    """Signal names of one file. The one hard rule: a file that is not plain UTF-8 text (NUL,
    invalid UTF-8, a compressed-stream or archive signature anywhere) carries `binary`, and only a
    decision for the exact blob that accepts `binary` clears it; a person looked at it. Unpacking
    archives is a hint on top: what it finds in members is named, and an archive it cannot read
    whole is `unreadable_archive` or `archive_too_big`. Recognising every container format is not
    a guarantee and is not attempted. A `domain_*` signal (the repo's signals file) matches the
    path plus the content, so a path or a member name alone can be the finding."""
    found = {"deny_marker"} if deny_hit(deny, data) else set()
    text = data.decode("utf-8") if is_text(data) else data.decode("latin-1")
    # a domain_* signal matches the path plus the content (archive members: name plus content);
    # the built-in signals stay content-only
    # a member of a ZIP/TAR is matched by its own name inside the archive, not by the composed
    # `archive!member` label (ревью Codex #904, п. 1)
    own = name if member is None else member
    found |= {k for k, r in rx.items() if r.search(f"{own}\n{text}" if k.startswith("domain_") else text)}
    if not is_text(data):
        found.add("binary")  # every non-text file, archives included: no magic bytes exempt one
    if ARCHIVE.search(name) or EMBEDDED.search(data) or zipfile.is_zipfile(io.BytesIO(data)):
        try:
            members = list(unpack(name, data, budget))
        except RecursionError:
            raise  # a RuntimeError subclass, but the audit ran out of stack: tool error, exit 2
        except OSError as e:
            if e.errno is not None:
                raise  # a system error (ENOMEM, EIO, ...): tool error, exit 2
            return found | {"unreadable_archive"}  # bz2 and gzip report bad data as OSError without errno
        except DECODER_ERRORS as e:
            return found | {"archive_too_big" if str(e) == "archive_too_big" else "unreadable_archive"}
        if not members or all(not payload for _, payload in members):
            found.add("unreadable_archive")
        for inner, payload in members:
            # built-in signals also look at the member name alone; a domain signal sees the
            # member name and content together, as the signals file format says (п. 2)
            found |= {k for k, r in rx.items() if not k.startswith("domain_") and r.search(inner)}
            label = inner[len(name) + 1:] if inner.startswith(name + "!") else inner
            found |= signals_of(inner, payload, rx, budget, deny, member=label)
        return found
    return found


PATH_TOKEN = re.compile(r"[\w./@+~${}-]+")
ROOT_LEAD = re.compile(r"(?:(?:\.\.?|~|\$\{?\w+\}?)/)+")


# PHP read for declarations and imports: comments never declare anything, and neither do strings
# or heredocs (a declaration index fed by `// class C moved` would invent an open provider and
# hide the real private class). `#[` starts an attribute, not a comment. Keywords are matched
# case-insensitively, as PHP does.
PHP_OPEN = r"<\?(?!xml\b)(?:php\b|=)?"
PHP_LEX = re.compile(r"""(?s)(?P<comment>(?://|\#(?!\[))(?:(?!\?>)[^\n])*|/\*.*?(?:\*/|\Z))"""
                     rf"""|(?P<html>\?>.*?(?:{PHP_OPEN}|\Z))"""
                     r"""|(?P<string>'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"""  '"'
                     r"""|<<<[ \t]*(['"]?)([A-Za-z_]\w*)\4\r?\n.*?\n[ \t]*\5\b)""")
PHP_NAME = r"[A-Za-z_\x80-\xff][\w\x80-\xff]*"
PHP_DECL = re.compile(rf"(?<![$>:\\\w])(?P<ns>\bnamespace\b)\s*(?:(?P<name>{PHP_NAME}(?:\\{PHP_NAME})*)\s*[;{{]|\{{)"
                      rf"|(?<![:\w$])\b(?:class|interface|trait|enum)\s+(?P<cls>{PHP_NAME})", re.I)
PHP_USE = re.compile(r"(?<![$>:\\\w])\buse\b(?!\s*\()\s+([^;{}]+(?:\{[^{}]*\})?)\s*;", re.I)
PHP_TOKEN = re.compile(rf"(?<!->)(?<!::)(?<![$\\\w])\\?{PHP_NAME}(?:\\{PHP_NAME})*", re.I)
PHP_IMPORT = re.compile(rf"^\s*\\?({PHP_NAME}(?:\\{PHP_NAME})*)(?:\s+as\s+({PHP_NAME}))?\s*$", re.I)

PHP_STR = r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\""
PHP_HEREDOC = r"<<<[ \t]*(['\"]?)([A-Za-z_]\w*)\1\r?\n(?:.*?\n)??[ \t]*(?-i:\2)\b"
PHP_REQUIRE = re.compile(rf"{PHP_HEREDOC}|{PHP_STR}|(?<![$\\\w])(?<!->)(?<!::)(?P<require>(?:require|include)(?:_once)?)\b", re.I | re.S)
PHP_EXPR = re.compile(rf"\s*({PHP_STR}|\$\w+|\\?[A-Za-z_]\w*(?:\\[A-Za-z_]\w*)*|\d+|\S)", re.S)
PHP_LEVELS, PHP_CLOSE = re.compile(r"\s*,\s*(\d+)"), re.compile(r"\s*(?:,\s*)?\)")
PHP_GLUE = re.compile(r"\s*\.(?![.=])")
PHP_NESTING = 20  # brackets and calls inside one path expression
# A name in a path means every value given to it in the same file. php_code has already blanked
# comments and the HTML outside the tags. PHP_SCAN walks the code once: a string token is
# matched first and consumed, so what is inside it is data and never an assignment.
PHP_ASSIGN = r"(?<![$\w])(?<!->)\$(?P<assign>\w+)\s*(?P<op>\.=|=)(?!=)\s*"
PHP_CONST = rf"(?<!\w)(?:(?:public|protected|private|final)\s+)*const\s+(?P<constname>{PHP_NAME})\s*=\s*(?!=)"
PHP_DEFINE = r"(?<!\w)(?<!->)(?<!::)define\s*\(\s*"
PHP_SCAN = re.compile(rf"(?si:{PHP_STR}|{PHP_HEREDOC}|(?P<var>{PHP_ASSIGN})|(?P<const>{PHP_CONST})"
                      rf"|(?P<def>{PHP_DEFINE}))")
PHP_MEMBER = re.compile(r"\s*(?:->|::|\[|\()")  # $x->p, $x::p, $x['k'], $x(...): the member is read, not $x
PHP_COMMA = re.compile(r"\s*,")


def _php_str_value(raw: str, quote: str) -> str | None:
    """The literal a PHP string token holds, or None when it interpolates ($ or { in \"...\")."""
    if quote == '"' and ("$" in raw or "{" in raw):
        return None
    out, i = [], 0
    while i < len(raw):
        c = raw[i]
        if c == "\\" and i + 1 < len(raw) and raw[i + 1] in ("\\", quote):
            out.append(raw[i + 1])  # PHP unescapes \\ and \<quote>, everything else stays
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def php_code(text: str, keep_strings: bool) -> str:
    """PHP text with comments blanked, and strings too unless keep_strings. HTML around the PHP
    tags is not code (a `#` or an apostrophe there opens nothing): it ends the statement, as `?>` does."""
    def blank(m: re.Match) -> str:
        if m.group("html") is not None:
            return " ; "
        if m.group("comment") is not None or not keep_strings:
            return " "
        return m.group()
    first = re.search(PHP_OPEN, text)
    return PHP_LEX.sub(blank, text[first.end():]) if first else ""


def php_refs(text: str, classes: dict[str, set[str]]) -> set[str]:
    """Resolve class names against the namespace and class imports in PHP code."""
    code = php_code(text, keep_strings=False)
    events = sorted([(m.start(), 0, m) for m in PHP_DECL.finditer(code) if m.group("ns")]
                    + [(m.start(), 1, m) for m in PHP_USE.finditer(code)]
                    + [(m.start(), 2, m) for m in PHP_TOKEN.finditer(code)], key=lambda e: (e[0], e[1]))
    refs: set[str] = set()
    namespace, aliases = "", {}
    cursor = depth = namespace_depth = skip_until = brackets = 0
    attributes: list[int] = []
    for start, kind, m in events:
        segment = code[cursor:start]
        depth += segment.count("{") - segment.count("}")
        for bracket in re.finditer(r"[\[\]]", segment):
            pos = cursor + bracket.start()
            if bracket.group() == "[":
                brackets += 1
                if pos and code[pos - 1] == "#":
                    attributes.append(brackets)
            else:
                if attributes and attributes[-1] == brackets:
                    attributes.pop()
                brackets -= 1
        cursor = start
        if start < skip_until:
            continue
        if kind == 0:
            namespace, aliases = m.group("name") or "", {}
            namespace_depth = depth + int(m.group().endswith("{"))
            skip_until = m.end()
        elif kind == 1:
            if depth > namespace_depth:  # trait uses are references, not namespace imports
                continue
            clause = m.group(1).strip()
            if re.match(r"(?:function|const)\b", clause, re.I):
                skip_until = m.end()
                continue
            if "{" in clause:
                prefix, items = clause.split("{", 1)
                items = [prefix.strip().rstrip("\\") + "\\" + item.strip()
                         for item in items.rstrip("}").split(",")]
            else:
                items = clause.split(",")
            for item in items:
                imported = PHP_IMPORT.fullmatch(item)
                if imported:
                    name = imported.group(1)
                    aliases[(imported.group(2) or name.rsplit("\\", 1)[-1]).lower()] = name
                    refs |= classes.get(name.lower(), set())
            skip_until = m.end()
        else:
            before, after = code[max(0, start - 100):start], code[m.end():m.end() + 100]
            if re.search(r"\b(?:function\s+&?\s*|(?:class|interface|trait|enum)\s+)$", before, re.I):
                continue
            if re.match(r"\s*\(", after) and not re.search(r"\bnew\s+$", before, re.I) and not attributes:
                continue
            name = m.group()
            parts = name.lstrip("\\").split("\\")
            if name.startswith("\\"):
                resolved = name[1:]
            elif parts[0].lower() == "namespace" and len(parts) > 1:
                resolved = "\\".join(filter(None, [namespace, *parts[1:]]))
            elif parts[0].lower() in aliases:
                resolved = "\\".join([aliases[parts[0].lower()], *parts[1:]])
            else:
                resolved = "\\".join(filter(None, [namespace, name]))
            refs |= classes.get(resolved.lower(), set())
    return refs


def php_require_refs(text: str, path: str, private: set[str]) -> set[str]:
    """Private files require/include reaches through a path built from string literals, __DIR__,
    __FILE__, DIRECTORY_SEPARATOR, dirname(), realpath() and `.`; a variable or a constant of
    this file stands for every value assigned to it anywhere in the file ($p = ..., $p .= ...,
    const P = ..., define('P', ...)), because
    which assignment a use sees depends on the run and a missed file is worse than an extra
    finding a person decides. Anything else in the path (a value of another file, another call)
    makes it unknown. The path is built the way PHP does (`.` glues strings) under PATH_ROOT, so
    one that climbs above the repo root is simply not under it."""
    out: set[str] = set()
    code = php_code(text, keep_strings=True)
    file = f"{PATH_ROOT}/{path}"
    here = posixpath.dirname(file)
    matches = [m for m in PHP_REQUIRE.finditer(code) if m.group("require")]
    prepared = _php_prepare(code)
    # A relative path is taken from the working directory (a bare one too: the default include_path
    # is "."): the script's own folder (a web server) or the repo root (a command). Then PHP tries
    # the script's folder, which is the first of the two.
    for cwd in (here, PATH_ROOT):
        scope = _php_scope(code, file, cwd, prepared)
        for m in matches:
            values = _php_values(code, m.end(), file, cwd, 0, scope)[0]
            if values:
                out |= {_php_file(cwd, v).removeprefix(PATH_ROOT + "/") for v in values if v}
    return out & private


def _php_prepare(code: str) -> list[tuple[str, bool, int]]:
    """Assignments of <code> as written: (key, is `.=`, value position). PHP_SCAN walks the code
    once; a string token is matched first and consumed, so an assignment inside one is never seen
    (data, not code; php_code has already blanked comments and the HTML outside the tags)."""
    events: list[tuple[str, bool, int]] = []
    for m in PHP_SCAN.finditer(code):
        if m.group("var"):
            events.append(("$" + m.group("assign"), m.group("op") == ".=", m.end()))
        elif m.group("const"):
            events.append((m.group("constname").lower(), False, m.end()))
        elif m.group("def"):
            name = PHP_EXPR.match(code, m.end())
            if not (name and name.group(1)[0] in "'\"" and len(name.group(1)) > 1):
                continue
            key = _php_str_value(name.group(1)[1:-1], name.group(1)[0])
            comma = PHP_COMMA.match(code, name.end()) if key is not None else None
            if comma:
                events.append((key.rsplit("\\", 1)[-1].lower(), False, comma.end()))
    return events


def _php_scope(code: str, file: str, cwd: str,
               events: list[tuple[str, bool, int]]) -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]]:
    """(variables, constants) from <events> (see _php_prepare): a key means every
    value assigned to it in this file, whichever assignment a use sees at run time. Scope is
    not parsed — one file-wide union is the rule: an extra dependency is acceptable, a missed
    one is not. The limits are the Python side's: MAX_PATH_VALUES values a key, _capped lets
    the shortest new ones in."""
    vars: dict[str, frozenset[str]] = {}
    consts: dict[str, frozenset[str]] = {}
    scope = (vars, consts)
    users: dict[str, set[int]] = {}  # key -> assignments that read it
    # `$p .= '/a'` extends a value once, and only the ones written above it, or the repeats
    # (.bak.bak...) would crowd the real values out of the limit.
    extended: dict[str, dict[str, int]] = {}  # key -> value -> the assignment that last gave it
    queue = collections.deque(range(len(events)))  # until nothing changes: assignment order is no matter
    waiting = set(queue)
    while queue:
        i = queue.popleft()
        waiting.remove(i)
        key, dot, pos = events[i]
        store = vars if key.startswith("$") else consts
        known, last = store.get(key, frozenset()), extended.setdefault(key, {})
        reads: set[str] = set()
        if len(known) < MAX_PATH_VALUES:
            if dot:  # $p .= expr is $p = $p . expr: the left of the `.` is read too
                reads.add(key)
            found = _php_values(code, pos, file, cwd, 0, scope, reads=reads)[0] or frozenset()
            new: dict[str, int] = {}
            if dot or key in reads:  # self-reading: each known value once, in its own turn
                for value in (v for v in known if last.get(v, -1) < i):
                    store[key] = frozenset({value})
                    more = _php_values(code, pos, file, cwd, 0, scope,
                                       initial=frozenset({value}) if dot else None,
                                       reads=reads)[0] or frozenset()
                    new |= dict.fromkeys(more, i)
                store[key] = frozenset()
            else:
                new = dict.fromkeys(found, -1)
            store[key] = _capped(known, new)
            for name in reads:
                users.setdefault(name, set()).add(i)
            lowered = {v for v in known & new.keys() if new[v] < last.get(v, -1)}
            last |= {v: new[v] for v in (store[key] - known) | lowered}
            if store[key] != known or lowered:
                more = [j for j in users.get(key, ()) if j not in waiting]
                queue.extend(more)
                waiting.update(more)
    return scope


def _php_file(base: str, value: str) -> str:
    """The absolute path a string names from <base>; POSIX normpath would keep a leading `//`."""
    return "/" + posixpath.normpath(posixpath.join(base, value)).lstrip("/")


def _php_dirname(value: str) -> str:
    """dirname() of PHP: above a bare name is ".", and of nothing is nothing."""
    bare = value.rstrip("/")
    if not bare:
        return value[:1]
    above = posixpath.dirname(bare)
    return (above.rstrip("/") or "/") if above else "."


def _php_values(code: str, pos: int, file: str, cwd: str, depth: int, scope,
                initial: frozenset[str] | None = None,
                reads: set[str] | None = None) -> tuple[frozenset[str] | None, int]:
    """(the values or None when unknown, the end) of the string expression at <pos>, run in
    <cwd>: a variable or a constant of <scope> stands for every value given to it in the file.
    `.` glues the parts the way PHP does; <initial> is what is glued already (a `.=` writes
    $p . expr); <reads> collects the names the expression looked up."""
    vars, consts = scope
    values: frozenset[str] = initial if initial is not None else frozenset(("",))
    while True:
        m = PHP_EXPR.match(code, pos)
        token = m.group(1) if m else ""
        name = token.lstrip("\\").lower()
        if not m or depth > PHP_NESTING:
            return None, pos
        pos = m.end()
        if token[0] in "'\"" and len(token) > 1:
            text = _php_str_value(token[1:-1], token[0])
            part = None if text is None else frozenset({text})
        elif name == "__dir__":
            part = frozenset({posixpath.dirname(file)})
        elif name == "__file__":
            part = frozenset({file})
        elif name == "directory_separator":
            part = frozenset({"/"})
        elif token.startswith("$"):
            if reads is not None:
                reads.add(token)
            if PHP_MEMBER.match(code, pos):  # $x->p, $x::p, $x['k'], $x(...): the member is read, not $x
                return None, pos
            part = vars.get(token) or None
        elif token != "(" and name not in ("dirname", "realpath"):
            if PHP_MEMBER.match(code, pos):  # a call, a class constant or an element: not computed
                return None, pos
            else:
                key = name.rsplit("\\", 1)[-1]  # a namespace is not told apart: App\P and P are one name
                if reads is not None:
                    reads.add(key)
                part = consts.get(key) or None
        elif token == "(" or name in ("dirname", "realpath"):
            if token != "(":
                m = PHP_EXPR.match(code, pos)
                if not m or m.group(1) != "(":
                    return None, pos
                pos = m.end()
            part, pos = _php_values(code, pos, file, cwd, depth + 1, scope, reads=reads)
            levels = PHP_LEVELS.match(code, pos) if name == "dirname" else None
            if levels:
                pos = levels.end()
            closing = PHP_CLOSE.match(code, pos)
            if part is None or not closing:
                return None, pos
            pos = closing.end()
            if name == "dirname":
                steps = min(int(levels.group(1)[:9]), MAX_PATH_VALUE) if levels else 1
                if steps < 1:  # an error in PHP
                    return None, pos
                for _ in range(steps):
                    above = _capped(frozenset(), map(_php_dirname, part))
                    if above == part:
                        break
                    part = above
            elif name == "realpath":  # always absolute, so what is around it sees the real folder
                part = _capped(frozenset(), (_php_file(cwd, v) for v in part))
        else:
            return None, pos
        if part is None:
            return None, pos
        values = _path_glue(values, part)
        glue = PHP_GLUE.match(code, pos)
        if not glue:
            return values, pos
        pos = glue.end()


def _php_path(code: str, pos: int, file: str, cwd: str, depth: int) -> tuple[str | None, int]:
    """(the value or None when unknown, the end) of the one-valued string expression at <pos>."""
    values, end = _php_values(code, pos, file, cwd, depth, ({}, {}))
    return (next(iter(values)), end) if values and len(values) == 1 else (None, end)


def path_refs(text: str, names: set[str], deep: set[str], longest: int | None = None,
              spaced: set[str] | None = None) -> set[str]:
    """Private paths named in <text>: a path-like token equals a private path, or ends with
    "/<private path with a directory>" (./x, $ROOT/x, ../x). A bare root name counts only whole."""
    if spaced is None:  # names that are not one path token (a space ...): found as a substring
        spaced = {n for n in names if not PATH_TOKEN.fullmatch(n)}
    out = {n for n in spaced if n in text}
    for tok in PATH_TOKEN.findall(text):
        tok = tok.rstrip(".")
        lead = ROOT_LEAD.match(tok)
        if lead and tok[lead.end():] in names:
            out.add(tok[lead.end():])
        if tok in names:
            out.add(tok)
        # only suffixes no longer than the longest private name can match: bounded work per token
        limit = max(map(len, deep), default=0) if longest is None else longest
        i = tok.find("/", max(0, len(tok) - limit - 1))
        while i != -1:
            if tok[i + 1:] in deep:
                out.add(tok[i + 1:])
            i = tok.find("/", i + 1)
    return out


def py_imports(text: str, path: str = "") -> set[str]:
    """Imported module names; relative imports resolved against <path>'s directory."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # SyntaxWarning of the scanned file, not of the audit
            t = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    mods = set()
    for n in ast.walk(t):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif (isinstance(n, ast.Call) and n.args and isinstance(n.args[0], ast.Constant)
              and isinstance(n.args[0].value, str)
              and ((isinstance(n.func, ast.Attribute) and n.func.attr == "import_module"
                    and isinstance(n.func.value, ast.Name) and n.func.value.id == "importlib")
                   or (isinstance(n.func, ast.Name) and n.func.id in ("import_module", "__import__")))):
            mods.add(n.args[0].value)  # importlib.import_module("pkg.mod"), __import__("pkg.mod")
        elif isinstance(n, ast.ImportFrom):
            if n.level:
                pkg = path.split("/")[:-1]
                if n.level - 1 > len(pkg):
                    continue
                pkg = pkg[: len(pkg) - (n.level - 1)]
                base = ".".join(pkg + ([n.module] if n.module else []))
            else:
                base = n.module or ""
            if base:
                mods.add(base)
                mods |= {f"{base}.{a.name}" for a in n.names}
    return mods


def _py_tree(text: str) -> ast.Module:
    """The AST of <text>. A file with a syntax error is not an empty answer: every line that
    parses alone (its leading indentation ignored) contributes its statements, in order
    (shortcut: multi-line statements around a broken line are lost to the fallback, until a
    token-level parser is warranted)."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # SyntaxWarning of the scanned file, not of the audit
            return ast.parse(text)
    except (SyntaxError, ValueError):
        pass
    stmts = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                stmts.extend(ast.parse(line.lstrip()).body)
        except (SyntaxError, ValueError):
            continue
    return ast.Module(body=stmts, type_ignores=[])


MAX_PATH_VALUES = 64  # values one variable or expression may hold


def py_path_refs(text: str, path: str, private: set[str]) -> set[str]:
    """Private files reached by path variables assigned from __file__ (Path(...)
    .parent/.parents[N]/.resolve()/.joinpath(), os.path dirname/join/abspath/realpath/normpath,
    or another such variable plus literal parts), wherever their `/`-glued literal parts name one.
    A variable stands for every value assigned to it anywhere in the file: which of them a use
    sees depends on the run, and a missed file is worse than an extra finding a person decides.
    Only literals and known variables count; anything else is skipped."""
    tree = _py_tree(text)
    assigned: list[tuple[int, str, list[ast.AST]]] = []
    nodes = list(ast.walk(tree))
    for node in nodes:
        value = getattr(node, "value", None)
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            targets = [node.target]
        elif isinstance(node, ast.AugAssign) and isinstance(node.op, (ast.Div, ast.Add)):  # p = p / "x"
            targets, value = [node.target], ast.BinOp(node.target, node.op, node.value)
        else:
            continue
        names = [t.id for t in targets if isinstance(t, ast.Name)]
        if value is not None and names:
            expr = _children_first(value)
            assigned += [(node.lineno, name, expr) for name in names]
    assigned.sort(key=lambda a: a[0])  # as written: ast.walk gives outer blocks first
    users: dict[str, list[int]] = {}  # variable -> assignments that read it
    own: set[int] = set()  # assignments that read the variable they assign
    for i, (_, target, expr) in enumerate(assigned):
        for name in {n.id for n in expr if isinstance(n, ast.Name)}:
            users.setdefault(name, []).append(i)
            if name == target:
                own.add(i)
    vars: dict[str, frozenset[str]] = {}
    # `x += ".bak"` reads its own variable: it extends a value once, and only after the ones written
    # above it, or the repeats (.bak.bak...) would crowd the real values out of the limit.
    extended: dict[str, dict[str, int]] = {}  # variable -> value -> the last assignment that extended it
    queue = collections.deque(range(len(assigned)))  # until nothing changes: assignment order is no matter
    waiting = set(queue)
    while queue:
        i = queue.popleft()
        waiting.remove(i)
        _, name, expr = assigned[i]
        known, last = vars.get(name, frozenset()), extended.setdefault(name, {})
        if len(known) < MAX_PATH_VALUES:
            if i in own:
                new = {}
                for value in [v for v in known if last[v] < i]:
                    vars[name] = frozenset({value})
                    new |= dict.fromkeys(py_path_values(expr, path, vars), i)
                vars[name] = frozenset()  # what does not come from the variable: base = base or X
                new |= dict.fromkeys(py_path_values(expr, path, vars), -1)
            else:
                new = dict.fromkeys(py_path_values(expr, path, vars), -1)
            vars[name] = _capped(known, new)
            lowered = {v for v in known & new.keys() if new[v] < last[v]}
            last |= {v: new[v] for v in (vars[name] - known) | lowered}
            if vars[name] != known or lowered:
                more = [j for j in users.get(name, ()) if j not in waiting]
                queue.extend(more)
                waiting.update(more)
    memo: dict[int, frozenset[str]] = {}
    found: set[str] = set()
    for node in reversed(nodes):  # children before parents: no recursion, however deep the expression
        memo[id(node)] = values = _path_step(node, path, vars, memo)
        found |= values
    return {posixpath.normpath(v).removeprefix(PATH_ROOT + "/") for v in found} & private


def _children_first(expr: ast.AST) -> list[ast.AST]:
    return list(ast.walk(expr))[::-1]


def py_path_values(expr: list[ast.AST], path: str, vars: dict[str, frozenset[str]]) -> frozenset[str]:
    """The paths a literal-built expression (its nodes, children first) may stand for."""
    memo: dict[int, frozenset[str]] = {}
    for node in expr:
        memo[id(node)] = _path_step(node, path, vars, memo)
    return memo[id(expr[-1])]


def _capped(known: frozenset[str], new) -> frozenset[str]:
    """<known> and as many of <new> as the limit lets in, the shortest (least extended) first."""
    more = sorted(set(new) - known, key=lambda v: (len(v), v))
    return known | frozenset(more[:MAX_PATH_VALUES - len(known)])


def _pure(value: str) -> str:
    """The text pathlib keeps for a path: no trailing or doubled slash, no `.` part, "." for nothing."""
    return str(PurePosixPath(value)) if not value or re.search(r"/(?:$|/|\.)|^\./", value) else value


@functools.lru_cache(maxsize=4096)
def _path_join(left: frozenset[str], right: frozenset[str], pure: bool) -> frozenset[str]:
    out = {posixpath.join(a, b) for a in left for b in right if len(a) + len(b) < MAX_PATH_VALUE}
    return _capped(frozenset(), map(_pure, out) if pure else out)


@functools.lru_cache(maxsize=4096)
def _path_glue(left: frozenset[str], right: frozenset[str]) -> frozenset[str]:
    """`+` and an f-string: the text goes on as it is."""
    return _capped(frozenset(), {a + b for a in left for b in right if len(a) + len(b) < MAX_PATH_VALUE})


def _path_absolute(values: frozenset[str]) -> frozenset[str]:
    """A relative path is taken from the repo root, where the commands of a repo are run."""
    return frozenset(posixpath.normpath(posixpath.join(PATH_ROOT, v)) for v in values)


def _path_above(base: frozenset[str], steps: int, bare: str = ".") -> frozenset[str]:
    """<steps> levels up; above a bare name pathlib gives "." and os.path.dirname gives ""."""
    for _ in range(min(steps, MAX_PATH_VALUE)):
        above = frozenset(posixpath.dirname(v) or bare for v in base)
        if above == base:
            break
        base = above
    return base


def _path_step(node, path: str, vars: dict[str, frozenset[str]], memo: dict[int, frozenset[str]]) -> frozenset[str]:
    """The values of one node, those of its children being in <memo>: string constants, path
    variables, __file__, Path(...), .resolve(), .parent, .parents[N], .joinpath(), os.path
    functions and `/`. Anything else is the empty set (no guessing). A path from __file__ is
    absolute, under PATH_ROOT."""
    nothing: frozenset[str] = frozenset()

    def joined(parts: list, pure: bool) -> frozenset[str]:
        known = memo[id(parts[0])] if parts else nothing
        for part in parts[1:]:
            known = _path_join(known, memo[id(part)], pure)
        return frozenset(map(_pure, known)) if pure and len(parts) == 1 else known

    if isinstance(node, ast.Constant):
        if isinstance(node.value, str) and len(node.value) <= MAX_PATH_VALUE:
            return frozenset({node.value})
    elif isinstance(node, ast.Name):
        return frozenset({f"{PATH_ROOT}/{path}"}) if node.id == "__file__" else vars.get(node.id, nothing)
    elif isinstance(node, (ast.NamedExpr, ast.FormattedValue)):
        if isinstance(node, ast.NamedExpr) or node.format_spec is None:
            return memo[id(node.value)]
    elif isinstance(node, ast.IfExp):
        return _capped(memo[id(node.body)], memo[id(node.orelse)])
    elif isinstance(node, ast.BoolOp):
        return functools.reduce(_capped, (memo[id(v)] for v in node.values))
    elif isinstance(node, ast.JoinedStr):
        return functools.reduce(_path_glue, (memo[id(v)] for v in node.values), frozenset({""}))
    elif isinstance(node, ast.Call) and all(k.arg == "strict" for k in node.keywords):  # resolve(strict=True)
        func, args = node.func, node.args
        name = _dotted_name(func) or ""
        module, _, last = name.rpartition(".")
        if last in ("Path", "PurePath", "PosixPath", "PurePosixPath") and module in ("", "pathlib"):
            return joined(args, True) if args else frozenset({"."})
        if module in ("", "path", "os.path", "posixpath") and args:  # "": from os.path import join
            if last == "join":
                return joined(args, False)
            if last == "dirname":
                return _path_above(memo[id(args[0])], 1, "")
            if last == "normpath":
                return frozenset(map(posixpath.normpath, memo[id(args[0])]))
            if last in ("abspath", "realpath"):
                return _path_absolute(memo[id(args[0])])
        if name in ("str", "os.fspath", "fspath") and len(args) == 1:
            return memo[id(args[0])]
        if isinstance(func, ast.Attribute):
            base = memo[id(func.value)]
            if func.attr == "resolve":
                return _path_absolute(base)
            if func.attr == "absolute":  # keeps `..`, unlike resolve()
                return _path_join(frozenset({PATH_ROOT}), base, True)
            if func.attr in ("as_posix", "__str__", "__fspath__") and not args:
                return base
            if func.attr == "joinpath" and args:
                return joined([func.value, *args], True)
            if func.attr == "with_name" and len(args) == 1:
                return _path_join(_path_above(base, 1), memo[id(args[0])], True)
    elif isinstance(node, ast.Attribute) and node.attr == "parent":
        return _path_above(memo[id(node.value)], 1)
    elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) \
            and node.value.attr == "parents" and isinstance(node.slice, ast.Constant) \
            and isinstance(node.slice.value, int) and node.slice.value >= 0:
        return _path_above(memo[id(node.value.value)], node.slice.value + 1)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return joined([node.left, node.right], True)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _path_glue(memo[id(node.left)], memo[id(node.right)])
    return nothing


def _dotted_name(node) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else None


def module_files(mod: str, files: set[str], prefix: str = ".") -> set[str]:
    base = mod.replace(".", "/")
    out = set()
    roots = ("", "src/", "scripts/", "tests/", "tools/", "lib/")
    if prefix != ".":
        roots += tuple(f"{prefix}/{r}" for r in roots)
    for root in roots:
        for cand in (f"{root}{base}.py", f"{root}{base}/__init__.py"):
            if cand in files:
                out.add(cand)
    return out


def percent(text: str) -> float:
    """A finite number from 0 to 100 (nan, inf and out-of-range values are refused, exit 2)."""
    try:
        v = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text}") from None
    if not math.isfinite(v) or not 0 <= v <= 100:
        raise argparse.ArgumentTypeError(f"must be a finite number from 0 to 100: {text}")
    return v


def write_outputs(a: argparse.Namespace, report: dict, pending: list[str]) -> None:
    if a.report:
        a.report.write_text(json.dumps(report, ensure_ascii=True, indent=1))
    if a.pending:
        a.pending.write_bytes(("\n".join(pending) + ("\n" if pending else "")).encode("utf-8", "surrogateescape"))


class BlobReader:
    """One Git process per audit. Only immutable content is reused, never verdicts."""

    def __init__(self, process):
        self.process = process
        self.cache = {}
        self.remaining = 16 * 1024 * 1024

    def read(self, oid: str) -> bytes:
        if oid in self.cache:
            return self.cache[oid]
        if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", oid):
            fail("invalid blob id")
        request = oid.encode("ascii")
        self.process.stdin.write(request + b"\n")
        self.process.stdin.flush()
        stream = self.process.stdout
        header = stream.readline(128)
        match = re.fullmatch(request + rb" blob ([0-9]+)\n", header)
        if not match:
            fail(f"missing or invalid Git blob header for {oid}")
        size = int(match[1])
        data = stream.read(size)
        if len(data) != size or stream.read(1) != b"\n":
            fail(f"incomplete Git blob {oid}")
        if size <= self.remaining:
            self.cache[oid] = data
            self.remaining -= size
        return data

    def finish(self):
        self.process.stdin.close()
        if self.process.stdout.read(1) or self.process.wait() != 0:
            fail("git cat-file --batch failed or returned trailing data")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repo", type=Path)
    ap.add_argument("--rev", required=True)
    ap.add_argument("--report", type=Path)
    ap.add_argument("--pending", type=Path, help="write public files that need a review decision (path, blob)")
    ap.add_argument("--max-private", type=percent, default=10.0, help="percent of files, 0-100 (default 10)")
    a = ap.parse_args(argv)
    repo = a.repo.resolve()
    if git(repo, "rev-parse", "--is-bare-repository").strip() == "false":
        repo = Path(git(repo, "rev-parse", "--show-toplevel").removesuffix("\n"))
    rev = git(repo, "rev-parse", "--verify", f"{a.rev}^{{commit}}").strip()
    if git(repo, "for-each-ref", "--format=%(refname)", "refs/replace/"):
        fail("the repository has refs/replace/: objects could read differently from the tree")

    conf_name = os.environ.get("REPO_SPLIT_CONF_PATH", ".github/repo-split.conf")
    deny_name = os.environ.get("REPO_SPLIT_DENY_PATH", ".github/repo-split.deny")
    sig_name = os.environ.get("REPO_SPLIT_SIGNALS_PATH", ".github/repo-split.signals")
    dec_name = os.environ.get("REPO_SPLIT_DECISIONS", ".github/repo-split.decisions")
    conf_b, deny_b, dec_b, sig_b = (file_at(repo, rev, n) for n in (conf_name, deny_name, dec_name, sig_name))
    if conf_b is None or deny_b is None:
        fail(f"{conf_name} and {deny_name} must exist at {rev}")
    if b"SCHEME=snapshot" not in conf_b:
        fail("audit works on SCHEME=snapshot")
    try:
        private_rules, decided, accepted_depends = parse_decisions((dec_b or b"").decode("utf-8"))
    except UnicodeDecodeError:
        fail(f"{dec_name} is not UTF-8")
    domain_rx = {}
    if sig_b is not None:
        try:
            domain_rx = parse_domain_signals(sig_b.decode("utf-8"), sig_name)
        except UnicodeDecodeError:
            fail(f"{sig_name} is not UTF-8")

    with tempfile.TemporaryDirectory() as d, memory_file(deny_b) as deny:
        conf = Path(d, "conf")
        conf.write_bytes(conf_b)
        pub, prefix = public_set(repo, rev, conf, deny)

    markers = [l for l in deny_b.split(b"\n") if not re.fullmatch(rb"\s*(#.*)?", l)]
    with subprocess.Popen(["git", "-C", str(repo), "cat-file", "--batch"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=GIT_ENV) as process, \
            memory_file(b"\n".join(markers) + b"\n") as deny:
        return scan(a, repo, rev, pub, prefix, domain_rx, deny if markers else None, private_rules,
                    decided, accepted_depends, BlobReader(process))


def scan(a, repo, rev, pub, prefix, domain_rx, deny_arg, private_rules,
         decided, accepted_depends, reader):
    entries = tree(repo, rev)
    files = set(entries)
    pub_src = set(pub.values())
    rx = {k: re.compile(v) for k, v in SIGNALS.items()}
    rx.update(domain_rx)
    deny_hit(deny_arg, b"")  # a broken pattern is a configuration error (exit 2), not "no match"

    findings, pending = [], []
    # 1. every file is public or under a private rule
    for f in sorted(files):
        if f not in pub_src and not covered(f, private_rules):
            findings.append({"check": "unclassified", "path": f})
    # 1b. a private rule wins over INCLUDE: a public file whose private path (or public path) a rule
    #     covers is a conflict, whatever its decision says
    #     A rule naming exactly one private file that an INCLUDE src:dst copy replaces at the same
    #     path (no PREFIX: both layouts share coordinates) is the intended pairing, not a conflict.
    #     References to the replaced original stay `depends`: whether a reference reaches the copy
    #     cannot be read from the text (Codex, rounds 1-11 on #871).
    for public_path, src in sorted(pub.items()):
        replaces = prefix == "." and src != public_path and public_path in files
        rules = [r for r in private_rules if not (replaces and r == public_path)]
        rule = covered(src, private_rules) or covered(public_path, rules)
        if rule:
            findings.append({"check": "conflict", "path": public_path, "private": src, "rule": rule})
    # 2-4. every public file: reviewed for its exact blob, no unaccepted signal, no private reference
    private_files = files - pub_src
    names = set()
    for p in private_files:
        names.add(p)
        if prefix != "." and p.startswith(prefix + "/"):
            names.add(p[len(prefix) + 1:])  # as code under the prefix writes it
    # the private files each name can stand for (cfg/key and, under PREFIX=app, app/cfg/key): a
    # depends decision removes a name only while it stands for exactly the file the person confirmed
    named_by = {}
    for p in private_files:
        named_by.setdefault(p, set()).add(p)
        if prefix != "." and p.startswith(prefix + "/"):
            named_by.setdefault(p[len(prefix) + 1:], set()).add(p)
    deep = {n for n in names if "/" in n}
    longest = max(map(len, deep), default=0)
    spaced = {n for n in names if not PATH_TOKEN.fullmatch(n)}  # once, not per file
    php_classes: dict[str, set[str]] = {}
    twig_names: dict[tuple[str, str], set[str]] = {}
    for p in files:
        mode, blob = entries[p]
        if (not p.endswith(".php") or mode not in ("100644", "100755")
                or {"vendor", "node_modules"} & set(p.split("/"))):
            continue
        text = reader.read(blob).decode("utf-8", "replace")
        namespace = ""
        code = php_code(text, keep_strings=False)
        for m in PHP_DECL.finditer(code):
            if m.group("ns") is not None:
                namespace = m.group("name") or ""  # `namespace {` is the global namespace
            elif namespace and not re.search(r"\bnew\s*$", code[:m.start()][-40:], re.I):
                php_classes.setdefault((namespace + "\\" + m.group("cls")).lower(), set()).add(p)
        for m in re.finditer(r"\bnew\s+(?:\\?[\w\\]+\\)?Twig(Function|Filter)\s*\(\s*(['\"])([\w]+)\2",
                             php_code(text, keep_strings=True), re.I):
            twig_names.setdefault((m.group(1).capitalize(), m.group(3)), set()).add(p)
    # Which file a name resolves to at run time: only declarations outside tests count. Tests and
    # fixtures re-declare vendor classes and Twig functions as stubs (Twig\TwigFunction,
    # Symfony\..., Shopware\Core\...), so a declaration there says nothing about where the name
    # lives. A name declared in an open file outside tests is not a dependency; declared only in
    # private files outside tests it is one, on each of them. An open test that does need a
    # private test's class fails in the test run of the exported tree (snapshot_test.sh).
    test_dirs = {"tests", "test", "Tests", "Test", "fixtures", "__tests__"}
    def providers(paths: set[str]) -> set[str]:
        chosen = {p for p in paths if not test_dirs & set(p.split("/")[:-1])}
        return set() if chosen - private_files else chosen
    php_classes = {n: ps for n, ps in ((n, providers(ps)) for n, ps in php_classes.items()) if ps}
    twig_names = {n: ps for n, ps in ((n, providers(ps)) for n, ps in twig_names.items()) if ps}

    def private_refs(path: str, text: str) -> set[str]:
        """Private files referenced by paths, imports, PHP classes or Twig names."""
        refs = path_refs(text, names, deep, longest, spaced)
        if path.endswith(".py"):
            for mod in py_imports(text, path):
                refs |= module_files(mod, files, prefix) & private_files
            refs |= py_path_refs(text, path, private_files)
        if path.endswith(".php"):
            refs |= php_refs(text, php_classes)
            refs |= php_require_refs(text, path, private_files)
        else:
            for m in re.finditer(r"(?<!\w)[A-Za-z_\x80-\xff][\w\x80-\xff]*(?:\\[A-Za-z_\x80-\xff][\w\x80-\xff]*)+", text.replace("\\\\", "\\")):
                refs |= php_classes.get(m.group().lower(), set())
        if path.endswith(".twig"):
            for m in re.finditer(r"\|\s*([A-Za-z_]\w*)|\b([A-Za-z_]\w*)\s*\(", text):
                kind, name = ("Filter", m.group(1)) if m.group(1) else ("Function", m.group(2))
                refs |= twig_names.get((kind, name), set())
        if path.endswith(".xml"):
            for m in re.finditer(r"<import\b[^>]*\bresource\s*=\s*(['\"])(.*?)\1", text):
                target = posixpath.normpath(posixpath.join(posixpath.dirname(path), m.group(2)))
                if any(c in target for c in "*?["):
                    parts = target.split("/")
                    refs |= {p for p in private_files if len(p.split("/")) == len(parts)
                             and all(fnmatch.fnmatchcase(s, pattern) for s, pattern in zip(p.split("/"), parts))}
                elif target in private_files:
                    refs.add(target)
        return refs - {path}

    for public_path, src in sorted(pub.items()):
        mode, blob = entries[src]
        decision = decided.get(public_path)
        if not decision or decision[0] != blob:
            findings.append({"check": "unreviewed", "path": public_path, "blob": blob,
                             "stale": bool(decision)})
            pending.append(f"{public_path}\t{blob}")
        accepted = decision[1] if decision and decision[0] == blob else set()
        data = reader.read(blob)
        sig = signals_of(public_path, data, rx, [MAX_ARCHIVE_BYTES], deny_arg) - accepted
        if sig:
            findings.append({"check": "signal", "path": public_path, "signals": sorted(sig)})
        if b"\0" not in data[:8000]:
            text = data.decode("utf-8", "replace")
            refs = private_refs(src, text) - {src}
            confirmed = {priv for pp, b, priv in accepted_depends if pp == public_path and b == blob}
            refs = {n for n in refs if not (len(named_by.get(n, ())) == 1 and named_by[n] <= confirmed)}
            if refs:
                findings.append({"check": "depends", "path": public_path, "private": sorted(refs)[:20]})
    # 5. private share
    share = 100.0 * len(private_files) / max(len(files), 1)
    if share > a.max_private:
        findings.append({"check": "oversized", "private_percent": round(share, 1), "max": a.max_private})

    # informational: private files that look openable, private tests with a public closure
    could_open = []
    for f in sorted(private_files):
        rule = covered(f, private_rules)
        mode, blob = entries[f]
        if mode not in ("100644", "100755") or rule == f:
            continue
        data = reader.read(blob)
        if signals_of(f, data, rx, [MAX_ARCHIVE_BYTES], deny_arg):
            continue
        try:
            if is_text(data) and private_refs(f, data.decode("utf-8")):
                continue  # it names another private file: opening it alone would break
        except (RecursionError, MemoryError):  # the parser's stack overflow is a MemoryError
            continue  # too deep to parse: not suggested (a hint list, not a finding)
        could_open.append(f)
    tests_could_open = []
    py_cache: dict[str, set[str]] = {}

    def closure(f: str, seen: set[str]) -> set[str]:
        if f in seen or not f.endswith(".py") or entries[f][0] not in ("100644", "100755"):
            return seen  # a submodule or a link is not a Python file to read
        seen.add(f)
        if f not in py_cache:
            text = reader.read(entries[f][1]).decode("utf-8", "replace")
            py_cache[f] = set().union(*[module_files(m, files, prefix) for m in py_imports(text, f)] or [set()])
        for dep in py_cache[f]:
            closure(dep, seen)
        return seen

    for f in sorted(private_files):
        if not re.search(r"(^|/)test_[^/]*\.py$", f):
            continue
        try:
            if (closure(f, set()) - {f}) <= pub_src:
                tests_could_open.append(f)
        except (RecursionError, MemoryError):  # the parser's stack overflow is a MemoryError
            continue  # too deep to parse or to follow: not suggested (a hint list, not a finding)

    reader.finish()
    report = {"audit_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "rev": rev, "files": len(files), "public": len(pub), "private": len(private_files),
              "private_percent": round(share, 1), "findings": findings,
              "could_open": could_open, "tests_could_open": tests_could_open}
    try:
        write_outputs(a, report, pending)
    except OSError as e:
        fail(f"cannot write the report: {e}")
    counts: dict[str, int] = {}
    for f in findings:
        counts[f["check"]] = counts.get(f["check"], 0) + 1
    print(f"files {len(files)}, public {len(pub)}, private {len(private_files)} ({share:.1f}%)", file=sys.stderr)
    print(f"findings: {counts or 'none'}; could open: {len(could_open)} files, {len(tests_could_open)} tests",
          file=sys.stderr)
    return 1 if findings else 0


def run(argv: list[str] | None = None) -> int:
    """main() with one rule: 1 only for findings; anything unexpected is exit 2."""
    if not DECODERS_OK:
        print("audit: this Python lacks one of the bz2, gzip, lzma, zlib modules", file=sys.stderr)
        return 2
    try:
        return main(argv)
    except SystemExit:
        raise
    except BaseException as e:  # noqa: BLE001 - KeyboardInterrupt, OSError, bugs: never exit 1
        print(f"audit: tool error: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(run())
