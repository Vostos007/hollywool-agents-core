"""repo-split audit.py: every file is classified, every public file is reviewed, nothing private leaks."""
from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

AUDIT = Path(__file__).resolve().parents[1] / "repo-split" / "audit.py"
CONF = """PUBLIC_REPO=example/public
SCHEME=snapshot
PREFIX=.
INCLUDE=src
EXCLUDE=src/hidden
"""


def git(repo: Path, *args: str, input_text: str | None = None) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          input=input_text).stdout


def blob(repo: Path, path: str) -> str:
    return git(repo, "hash-object", str(repo / path)).strip()


class Repo:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        git(root, "config", "user.name", "t")
        git(root, "config", "user.email", "t@example.com")
        self.write(".github/repo-split.conf", CONF)
        self.write(".github/repo-split.deny", "internal-db-name\n")
        self.private_rules = [".github/", "src/hidden/"]
        self.public: dict[str, str] = {}
        self.accepted: list[tuple[str, str]] = []  # (open path, private path): depends decisions

    def write(self, path: str, data: str | bytes) -> None:
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data.encode() if isinstance(data, str) else data)

    def approve(self, path: str, signals: str = "-") -> None:
        self.public[path] = signals

    def audit(self, *extra: str) -> tuple[int, dict, str]:
        lines = [f"private\t{r}\ttest rule" for r in self.private_rules]
        lines += [f"public\t{p}\t{blob(self.root, p)}\t{s}\tread by a reviewer" for p, s in self.public.items()]
        lines += [f"depends\t{p}\t{blob(self.root, p)}\t{d}\treaches the open copy" for p, d in self.accepted]
        self.write(".github/repo-split.decisions", "\n".join(lines) + "\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "c")
        report = self.root.parent / "report.json"
        r = subprocess.run([sys.executable, str(AUDIT), str(self.root), "--rev", "HEAD", "--report", str(report), *extra],
                           capture_output=True, text=True)
        data = json.loads(report.read_text()) if report.exists() and r.returncode in (0, 1) else {}
        return r.returncode, data, r.stderr


def checks(report: dict) -> dict[str, list]:
    out: dict[str, list] = {}
    for f in report["findings"]:
        out.setdefault(f["check"], []).append(f)
    return out


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    r = Repo(tmp_path / "priv")
    r.write("src/a.py", "print('open')\n")
    r.write("src/hidden/conf.py", "DB = 1\n")
    r.approve("src/a.py")
    return r


def test_clean_split_passes(repo):
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 0, err
    assert rep["findings"] == []
    assert rep["public"] == 1


def test_file_outside_include_and_rules_is_unclassified(repo):
    repo.write("notes/plan.md", "x\n")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert [f["path"] for f in checks(rep)["unclassified"]] == ["notes/plan.md"]


def test_public_file_without_decision_and_after_change_is_unreviewed(repo):
    repo.write("src/b.py", "print('b')\n")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert [(f["path"], f["stale"]) for f in checks(rep)["unreviewed"]] == [("src/b.py", False)]
    repo.approve("src/b.py")
    assert repo.audit("--max-private", "100")[0] == 0
    # change after the decision: the old decision no longer counts
    decisions = (repo.root / ".github/repo-split.decisions").read_text()
    repo.write("src/b.py", "print('changed')\n")
    repo.write(".github/repo-split.decisions", decisions)
    git(repo.root, "add", "-A")
    git(repo.root, "commit", "-q", "-m", "change")
    report = repo.root.parent / "r2.json"
    r = subprocess.run([sys.executable, str(AUDIT), str(repo.root), "--rev", "HEAD", "--report", str(report),
                        "--max-private", "100"], capture_output=True, text=True)
    assert r.returncode == 1
    got = checks(json.loads(report.read_text()))["unreviewed"]
    assert [(f["path"], f["stale"]) for f in got] == [("src/b.py", True)]


KEY = "-----BEGIN " + "RSA PRIVATE KEY-----"
CANARIES = {
    "private_key": KEY + "\n",
    "secret_assignment": "api" + "_key = '" + "Ab12" * 4 + "'\n",
    "ipv4_public": "host = '8.8." + "4.4'\n",
    "email": "write to boss" + "@demo-mail.example\n",
    "phone": "call +33 6 12 34 56 78\n",
    "iban": "FR76 3000 6000 0112 3456 7890 189\n",
    "host_path": "open('/var/" + "lib/demo/x')\n",
    "remote_access": "ssh deploy" + "@box\n",
    "deny_marker": "url = 'internal-db-name'\n",
}


@pytest.mark.parametrize("signal", sorted(CANARIES))
def test_each_private_signal_is_caught(repo, signal):
    repo.write("src/leak.txt", CANARIES[signal])
    repo.approve("src/leak.txt")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert signal in checks(rep)["signal"][0]["signals"]


def test_accepted_signal_for_the_exact_blob_is_not_a_finding(repo):
    repo.write("src/doc.md", "contact: team" + "@demo-mail.example\n")
    repo.approve("src/doc.md", "email")
    assert repo.audit("--max-private", "100")[0] == 0


# ---- domain signals from .github/repo-split.signals ----

SIGFILE = ("# shop domain signals\n"
           "payment\t(?i)payment|unpaid\n"
           "returns\treturns_vendor/\n"
           "\n")


def test_domain_signal_matched_by_content(repo):
    repo.write(".github/repo-split.signals", SIGFILE)
    repo.write("src/leak.php", "handle_payment($order);\n")
    repo.approve("src/leak.php")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert checks(rep)["signal"][0] == {"check": "signal", "path": "src/leak.php", "signals": ["domain_payment"]}


def test_domain_signal_matched_by_path_alone(repo):
    repo.write(".github/repo-split.signals", SIGFILE)
    repo.write("src/returns_vendor/notice.php", "plain text\n")
    repo.approve("src/returns_vendor/notice.php")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert checks(rep)["signal"][0] == {"check": "signal", "path": "src/returns_vendor/notice.php", "signals": ["domain_returns"]}


def test_domain_signal_decision_holds_only_for_its_exact_blob(repo):
    repo.write(".github/repo-split.signals", SIGFILE)
    repo.write("src/pay.php", "payment step\n")
    repo.approve("src/pay.php", "domain_payment")
    assert repo.audit("--max-private", "100")[0] == 0
    # a decision on the old blob does not clear the new one: keep the old decisions text and
    # run the audit manually, so repo.audit() does not rebuild the journal from the new blob
    decisions = (repo.root / ".github/repo-split.decisions").read_text()
    repo.write("src/pay.php", "payment step changed\n")
    repo.write(".github/repo-split.decisions", decisions)
    code, rep, _ = run_audit(repo.root, "--max-private", "100")
    assert code == 1
    assert checks(rep)["signal"][0] == {"check": "signal", "path": "src/pay.php", "signals": ["domain_payment"]}


def test_without_a_signals_file_payment_text_is_not_a_finding(repo):
    repo.write("src/pay.php", "payment step\n")
    repo.approve("src/pay.php")
    assert repo.audit("--max-private", "100")[0] == 0


@pytest.mark.parametrize("bad", [
    "payment\n",                 # no TAB
    "Payment\tx\n",              # name outside [a-z0-9_]+
    "payment\ta\npayment\tb\n",  # a second signal of the same name
    "payment\t[\n",              # the expression does not compile
    "payment\tx*\n",             # the expression matches an empty string
])
def test_broken_signals_file_is_a_configuration_error(repo, bad):
    repo.write(".github/repo-split.signals", bad)
    code, _, err = repo.audit()
    assert code == 2
    assert ".github/repo-split.signals line" in err


def test_domain_signal_in_an_archive_member_name(repo):
    import io
    import zipfile
    repo.write(".github/repo-split.signals", SIGFILE)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("UnpaidOrderReminder.php", "x = 1\n")
    repo.write("src/bulk.zip", buf.getvalue())
    repo.approve("src/bulk.zip")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert "domain_payment" in checks(rep)["signal"][0]["signals"]


def _archive(kind: str, member: str, content: bytes) -> bytes:
    import io
    import tarfile
    import zipfile
    buf = io.BytesIO()
    if kind == "zip":
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr(member, content)
    else:
        with tarfile.open(fileobj=buf, mode="w") as t:
            info = tarfile.TarInfo(member)
            info.size = len(content)
            t.addfile(info, io.BytesIO(content))
    return buf.getvalue()


@pytest.mark.parametrize("kind", ["zip", "tar"])
def test_anchored_domain_signal_sees_the_member_name_not_the_archive_label(repo, kind):
    """Ревью Codex #904, п. 1: примета `^payments/` сверяется с именем члена, а не с
    `src/data.zip!payments/order.php`. Решение, принявшее только binary, архив не пропускает."""
    repo.write(".github/repo-split.signals", "order\t^payments/\n")
    repo.write(f"src/data.{kind}", _archive(kind, "payments/order.php", b"hello\n"))
    repo.approve(f"src/data.{kind}", "binary")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1, rep
    assert "domain_order" in checks(rep)["signal"][0]["signals"]


def test_domain_signal_follows_the_name_newline_content_format_for_members(repo):
    """П. 2: доменная примета видит у члена строку «имя\\nсодержимое», а не имя отдельно:
    `order\\.php\\Z` не совпадает с `order.php\\nhello`."""
    repo.write(".github/repo-split.signals", "order\torder\\.php\\Z\n")
    repo.write("src/data.zip", _archive("zip", "order.php", b"hello\n"))
    repo.approve("src/data.zip", "binary")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 0, rep


def test_private_file_with_a_domain_signal_is_not_could_open(repo):
    repo.write("src/hidden/UnpaidOrderReminder.php", "x = 1\n")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 0, rep
    assert "src/hidden/UnpaidOrderReminder.php" in rep["could_open"]
    repo.write(".github/repo-split.signals", SIGFILE)
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 0, rep
    assert "src/hidden/UnpaidOrderReminder.php" not in rep["could_open"]


def test_signal_inside_a_gzip_and_broken_archive(repo):
    repo.write("src/data.json.gz", gzip.compress(CANARIES["email"].encode()))
    repo.write("src/bad.gz", b"\x1f\x8b not really gzip")
    repo.approve("src/data.json.gz")
    repo.approve("src/bad.gz")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    by_path = {f["path"]: f["signals"] for f in checks(rep)["signal"]}
    assert by_path == {"src/data.json.gz": ["binary", "email"], "src/bad.gz": ["binary", "unreadable_archive"]}


def test_every_binary_needs_a_decision_that_accepts_binary(repo):
    repo.write("src/blob.bin", b"\x00\x01\x02secret")
    repo.write("src/logo.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    repo.approve("src/blob.bin")
    repo.approve("src/logo.png", "binary")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert {f["path"]: f["signals"] for f in checks(rep)["signal"]} == {"src/blob.bin": ["binary"]}


def test_public_file_naming_a_private_file_depends(repo):
    repo.write("src/uses_path.sh", "cat src/hidden/conf.py\n")
    repo.write("src/uses_import.py", "from src.hidden import conf\n")
    repo.write("src/hidden/__init__.py", "")
    repo.approve("src/uses_path.sh")
    repo.approve("src/uses_import.py")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert {f["path"] for f in checks(rep)["depends"]} == {"src/uses_path.sh", "src/uses_import.py"}


def test_private_share_above_the_limit(repo):
    code, rep, _ = repo.audit("--max-private", "10")
    assert code == 1
    assert checks(rep)["oversized"][0]["max"] == 10


def test_malformed_decision_line_is_refused(repo):
    repo.private_rules.append("x/\t")  # empty reason
    code, _, err = repo.audit()
    assert code not in (0, 1)
    assert "decisions line" in err


def test_prefix_and_mapped_include_resolve_to_the_private_file(tmp_path):
    r = Repo(tmp_path / "p2")
    r.write(".github/repo-split.conf", CONF.replace("PREFIX=.", "PREFIX=app").replace("INCLUDE=src", "INCLUDE=docs:manual"))
    r.write("app/docs/a.md", "open\n")
    r.write("app/secret.md", "x\n")
    r.private_rules += ["app/secret.md"]
    lines = [f"private\t{p}\ttest rule" for p in r.private_rules]
    lines.append(f"public\tmanual/a.md\t{blob(r.root, 'app/docs/a.md')}\t-\tread by a reviewer")
    r.write(".github/repo-split.decisions", "\n".join(lines) + "\n")
    git(r.root, "add", "-A")
    git(r.root, "commit", "-q", "-m", "c")
    report = tmp_path / "rp.json"
    p = subprocess.run([sys.executable, str(AUDIT), str(r.root), "--rev", "HEAD", "--report", str(report),
                        "--max-private", "100"], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    rep = json.loads(report.read_text())
    assert rep["public"] == 1 and rep["findings"] == []


def test_export_list_failure_is_a_tool_error_not_a_finding(repo):
    repo.write(".github/repo-split.conf", CONF + "INCLUDE=missing\n")
    code, _, err = repo.audit()
    assert code == 2
    assert "matches nothing" in err


# ---- Codex round 1: each case below once returned 0 or crashed ----

def run_audit(root: Path, *extra: str) -> tuple[int, dict, str]:
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", "c")
    report = root.parent / f"{root.name}-report.json"
    report.unlink(missing_ok=True)
    r = subprocess.run([sys.executable, str(AUDIT), str(root), "--rev", "HEAD", "--report", str(report), *extra],
                       capture_output=True, text=True)
    return r.returncode, (json.loads(report.read_text()) if report.exists() else {}), r.stderr


def decisions(r: Repo, public: dict[str, str]) -> None:
    lines = [f"private\t{p}\ttest rule" for p in r.private_rules]
    lines += [f"public\t{p}\t{blob(r.root, src)}\t-\tread" for p, src in public.items()]
    r.write(".github/repo-split.decisions", "\n".join(lines) + "\n")


def test_prefix_is_the_one_the_shell_reads_not_a_cr_trick(tmp_path):
    r = Repo(tmp_path / "cr")
    r.write(".github/repo-split.conf", "PUBLIC_REPO=example/public\nSCHEME=snapshot\nPREFIX=app\n"
            "INCLUDE=docs:manual\n# note\rPREFIX=safe\n")
    r.write("app/docs/a.md", "x\n")
    r.private_rules.append("app/docs/")
    decisions(r, {"manual/a.md": "app/docs/a.md"})
    code, rep, err = run_audit(r.root, "--max-private", "100")
    assert code == 1, err
    assert [f["private"] for f in checks(rep)["conflict"]] == ["app/docs/a.md"]


def test_private_rule_wins_over_include(repo):
    repo.write("src/secret.py", "X = 1\n")
    repo.private_rules.append("src/secret.py")
    repo.approve("src/secret.py")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert [f["path"] for f in checks(rep)["conflict"]] == ["src/secret.py"]


def test_archive_hidden_in_an_image_is_seen(repo):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("x.txt", CANARIES["email"])
    repo.write("src/logo.gif", b"GIF89a\x00" + buf.getvalue() + b";")
    repo.approve("src/logo.gif")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert "binary" in checks(rep)["signal"][0]["signals"]


def test_text_inside_a_binary_is_seen(repo):
    repo.write("src/logo.png", b"\x89PNG\r\n\x1a\n\x00\x00" + CANARIES["email"].encode())
    repo.approve("src/logo.png")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert checks(rep)["signal"][0]["signals"] == ["binary", "email"]


def test_deny_markers_use_posix_ere_like_the_export(repo):
    repo.write(".github/repo-split.deny", "# comment\ninternal-[[:digit:]]+\n")
    repo.write("src/x.txt", "db internal-123\n")
    repo.write("src/y.json.gz", gzip.compress(b"internal-456"))
    repo.approve("src/x.txt")
    repo.approve("src/y.json.gz")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert {f["path"] for f in checks(rep)["signal"] if "deny_marker" in f["signals"]} == {"src/x.txt", "src/y.json.gz"}


def test_broken_deny_pattern_is_a_configuration_error(repo, tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    repo.write(".github/repo-split.deny", "[\n")
    code, _, err = repo.audit()
    assert code == 2, err
    assert list(scratch.iterdir()) == []


def test_private_deny_list_never_reaches_the_disk(repo, tmp_path, monkeypatch):
    """A killed audit cleans nothing up, so no program it starts may be given a copy on disk."""
    real, seen = shutil.which("grep"), tmp_path / "seen"
    fake = tmp_path / "bin" / "grep"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> {seen}\nexec {real} "$@"\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    repo.write(".github/repo-split.deny", "internal-[[:digit:]]+\n")
    code, _, err = repo.audit("--max-private", "100")
    assert code in (0, 1), err
    lists = [line for line in seen.read_text().splitlines() if "/fd/" in line or line.endswith("deny")]
    assert lists and all(line.startswith("/proc/") for line in lists)


def test_reference_to_a_private_root_file_depends(repo):
    repo.write("credentials.json", "{}\n")
    repo.private_rules.append("credentials.json")
    repo.write("src/run.sh", "cat credentials.json\n")
    repo.approve("src/run.sh")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert checks(rep)["depends"][0]["private"] == ["credentials.json"]


def test_python_import_under_a_prefix_depends(tmp_path):
    r = Repo(tmp_path / "pf")
    r.write(".github/repo-split.conf", "PUBLIC_REPO=example/public\nSCHEME=snapshot\nPREFIX=app\nINCLUDE=main.py\n")
    r.write("app/main.py", "import hidden.conf\n")
    r.write("app/hidden/__init__.py", "")
    r.write("app/hidden/conf.py", "X = 1\n")
    r.private_rules.append("app/hidden/")
    decisions(r, {"main.py": "app/main.py"})
    code, rep, err = run_audit(r.root, "--max-private", "100")
    assert code == 1, err
    assert "app/hidden/conf.py" in checks(rep)["depends"][0]["private"]


def test_second_public_decision_for_one_path_is_refused(repo):
    repo.write("src/b.py", "b\n")
    decisions(repo, {"src/a.py": "src/a.py", "src/b.py": "src/b.py"})
    text = (repo.root / ".github/repo-split.decisions").read_text()
    repo.write(".github/repo-split.decisions", text + f"public\tsrc/b.py\t{blob(repo.root, 'src/b.py')}\temail\tagain\n")
    code, _, err = run_audit(repo.root)
    assert code == 2
    assert "second public decision" in err


def test_corrupt_and_empty_gzip_are_unreadable(repo):
    good = gzip.compress(b"hello world" * 100)
    repo.write("src/bad.gz", good[:12] + b"\xff" * 30 + good[-8:])
    repo.write("src/empty.gz", b"")
    repo.approve("src/bad.gz")
    repo.approve("src/empty.gz")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert {f["path"]: f["signals"] for f in checks(rep)["signal"]} == {
        "src/bad.gz": ["binary", "unreadable_archive"], "src/empty.gz": ["unreadable_archive"]}


def test_name_with_invalid_utf8_still_gives_a_report(repo):
    import os
    os.makedirs(repo.root / "notes", exist_ok=True)
    with open(os.fsencode(repo.root / "notes") + b"/\xff.txt", "wb") as fh:
        fh.write(b"x\n")
    code, rep, err = repo.audit("--max-private", "100", "--pending", str(repo.root.parent / "pending.tsv"))
    assert code == 1, err
    assert len(checks(rep)["unclassified"]) == 1


def test_path_written_with_a_root_variable_or_dot_slash_depends(repo):
    repo.write("src/a.sh", 'cat "$ROOT/src/hidden/conf.py"\n')
    repo.write("src/b.sh", "cat ./src/hidden/conf.py.\n")
    repo.write("src/c.sh", "cat other/conf.py\n")  # same file name, another directory: not a reference
    for p in ("src/a.sh", "src/b.sh", "src/c.sh"):
        repo.approve(p)
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert {f["path"] for f in checks(rep)["depends"]} == {"src/a.sh", "src/b.sh"}


# ---- Codex round 2 ----

def test_archive_after_8000_bytes_of_text_is_an_archive(repo):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("x.txt", "internal-db-name")
    repo.write("src/logo.gif", b"GIF89a" + b"a" * 8000 + buf.getvalue() + b";")
    repo.approve("src/logo.gif")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert {"binary", "deny_marker"} <= set(checks(rep)["signal"][0]["signals"])


def test_compressed_text_in_a_png_still_needs_a_binary_decision(repo):
    import zlib
    repo.write("src/a.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\x10zTXt" + zlib.compress(CANARIES["email"].encode()))
    repo.approve("src/a.png")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert "binary" in checks(rep)["signal"][0]["signals"]


def test_zip_comment_and_member_names_are_scanned(repo):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("x", "harmless")
        z.writestr("boss" + "@demo-mail.example.txt", "harmless")
        z.comment = b"internal-db-name"
    repo.write("src/a.zip", buf.getvalue())
    repo.approve("src/a.zip", "binary")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert set(checks(rep)["signal"][0]["signals"]) == {"deny_marker", "email"}


def test_valid_gzip_of_nothing_is_unreadable(repo):
    repo.write("src/nothing.gz", gzip.compress(b""))
    repo.approve("src/nothing.gz", "binary")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert checks(rep)["signal"][0]["signals"] == ["unreadable_archive"]


def test_root_file_named_through_root_variable_or_parent_depends(repo):
    repo.write("credentials.json", "{}\n")
    repo.private_rules.append("credentials.json")
    repo.write("src/a.sh", 'cat "$ROOT/credentials.json"\n')
    repo.write("src/b.sh", "cat ../credentials.json\n")
    repo.write("src/c.sh", "cat ${HOME}/credentials.json\n")
    repo.write("src/d.sh", "cat config/credentials.json\n")  # another directory: not this file
    for p in ("src/a.sh", "src/b.sh", "src/c.sh", "src/d.sh"):
        repo.approve(p)
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert {f["path"] for f in checks(rep)["depends"]} == {"src/a.sh", "src/b.sh", "src/c.sh"}


def test_private_name_with_a_space_depends(repo):
    repo.write("src/hidden/a b.txt", "x\n")
    repo.write("src/run.sh", 'cat "src/hidden/a b.txt"\n')
    repo.approve("src/run.sh")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/a b.txt"]


def test_relative_import_of_a_private_module_depends(repo):
    repo.write("src/pkg/__init__.py", "")
    repo.write("src/pkg/main.py", "from .hidden import conf\nfrom . import secret\n")
    repo.write("src/pkg/hidden.py", "conf = 1\n")
    repo.write("src/pkg/secret.py", "X = 1\n")
    repo.write(".github/repo-split.conf", CONF + "EXCLUDE=src/pkg/hidden.py\nEXCLUDE=src/pkg/secret.py\n")
    repo.private_rules += ["src/pkg/hidden.py", "src/pkg/secret.py"]
    repo.approve("src/pkg/__init__.py")
    repo.approve("src/pkg/main.py")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert set(checks(rep)["depends"][0]["private"]) == {"src/pkg/hidden.py", "src/pkg/secret.py"}


def test_decisions_not_utf8_and_unwritable_report_are_tool_errors(repo):
    repo.write(".github/repo-split.decisions", b"private\t\xff/\treason\n")
    code, _, err = run_audit(repo.root)
    assert code == 2, err
    decisions(repo, {"src/a.py": "src/a.py"})
    git(repo.root, "add", "-A")
    git(repo.root, "commit", "-q", "-m", "ok")
    r = subprocess.run([sys.executable, str(AUDIT), str(repo.root), "--rev", "HEAD", "--max-private", "100",
                        "--report", str(repo.root.parent / "no-such-dir" / "r.json")], capture_output=True, text=True)
    assert r.returncode == 2, r.stderr


# ---- Codex round 3 ----

def test_zip_inside_a_gif_is_binary_and_archive(repo):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("x.txt", "harmless")
    repo.write("src/logo.gif", b"GIF89a\x01\x00\x01\x00\x00\x00\x00!\xfe" + buf.getvalue() + b"\x00;")
    repo.approve("src/logo.gif")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert checks(rep)["signal"][0]["signals"] == ["binary"]


def test_prefix_missing_in_the_working_tree_is_read_from_the_commit(tmp_path):
    import shutil
    r = Repo(tmp_path / "wt")
    r.write(".github/repo-split.conf", "PUBLIC_REPO=example/public\nSCHEME=snapshot\nPREFIX=app\nINCLUDE=a.md\n")
    r.write("app/a.md", "x\n")
    decisions(r, {"a.md": "app/a.md"})
    git(r.root, "add", "-A")
    git(r.root, "commit", "-q", "-m", "c")
    shutil.rmtree(r.root / "app")
    report = tmp_path / "wt.json"
    p = subprocess.run([sys.executable, str(AUDIT), str(r.root), "--rev", "HEAD", "--report", str(report),
                        "--max-private", "100"], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert json.loads(report.read_text())["public"] == 1


def test_refused_export_with_a_non_utf8_name_is_exit_2(repo):
    import os
    os.makedirs(os.fsencode(repo.root / "src") + b"/\xff", exist_ok=True)
    with open(os.fsencode(repo.root / "src") + b"/\xff/.env", "wb") as fh:
        fh.write(b"A=1\n")
    code, _, err = repo.audit("--max-private", "100")
    assert code == 2, err


def test_unreadable_journal_object_is_exit_2(repo):
    import os
    repo.audit("--max-private", "100")
    sha = git(repo.root, "rev-parse", "HEAD:.github/repo-split.decisions").strip()
    obj = repo.root / ".git" / "objects" / sha[:2] / sha[2:]
    os.chmod(obj, 0o644)
    obj.write_bytes(b"not a git object")
    r = subprocess.run([sys.executable, str(AUDIT), str(repo.root), "--rev", "HEAD", "--max-private", "100"],
                       capture_output=True, text=True)
    assert r.returncode == 2, r.stderr


# ---- Codex round 4 ----

def test_audit_given_a_subdirectory_sees_the_whole_repo(repo):
    repo.audit("--max-private", "100")
    (repo.root / "other").mkdir()
    r = subprocess.run([sys.executable, str(AUDIT), str(repo.root / "other"), "--rev", "HEAD", "--max-private", "100",
                        "--report", str(repo.root.parent / "sub.json")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert json.loads((repo.root.parent / "sub.json").read_text())["public"] == 1


def gif_with(payload: bytes) -> bytes:
    return b"GIF89a\x01\x00\x01\x00\x00\x00\x00!\xfe" + payload + b"\x00;"


def test_ustar_bytes_do_not_exempt_an_image_from_binary(repo):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("x.txt", "harmless")
    data = bytearray(gif_with(b"\x00" * 300 + buf.getvalue()))
    data[257:262] = b"ustar"
    repo.write("src/logo.gif", bytes(data))
    repo.approve("src/logo.gif")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert checks(rep)["signal"][0]["signals"] == ["binary"]


def test_empty_zip_with_a_comment_inside_an_image_stays_a_finding(repo):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.comment = b"note"
    repo.write("src/logo.gif", gif_with(buf.getvalue()))
    repo.approve("src/logo.gif", "binary")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert checks(rep)["signal"][0]["signals"] == ["unreadable_archive"]  # binary accepted, the hint remains


def run_patched(root: Path, patch: str) -> subprocess.CompletedProcess:
    """Run audit.py as __main__ after <patch> (Python source) changed the process."""
    code = "\n".join([
        "import runpy, subprocess, sys, tempfile",
        patch,
        f"sys.argv = ['audit.py', {str(root)!r}, '--rev', 'HEAD', '--max-private', '100']",
        f"runpy.run_path({str(AUDIT)!r}, run_name='__main__')",
    ])
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)


def test_grep_killed_by_a_signal_is_exit_2(repo):
    repo.audit("--max-private", "100")
    # The audit's own deny grep "dies by SIGKILL" (returncode -9); export.sh keeps the real grep.
    r = run_patched(repo.root, "\n".join([
        "real = subprocess.run",
        "def fake(cmd, *a, **k):",
        "    if cmd[0] == 'grep':",
        "        return subprocess.CompletedProcess(cmd, -9, b'', b'')",
        "    return real(cmd, *a, **k)",
        "subprocess.run = fake",
    ]))
    assert r.returncode == 2, r.stderr
    assert "deny list" in r.stderr


def test_no_usable_temp_directory_is_exit_2(repo):
    repo.audit("--max-private", "100")
    r = run_patched(repo.root, "\n".join([
        "def boom(*a, **k):",
        "    raise FileNotFoundError('no temp')",
        "tempfile.mkdtemp = boom",
    ]))
    assert r.returncode == 2, r.stderr
    assert "tool error" in r.stderr


# ---- the one hard rule (round 5): binary under any name, a scan of members is only a hint ----

def _containers() -> dict[str, bytes]:
    import bz2
    import io
    import lzma
    import tarfile
    import zipfile
    out = {"gzip": gzip.compress(b"x"), "bz2": bz2.compress(b"x"), "xz": lzma.compress(b"x")}
    for name, members in (("zip", {"x.txt": "x"}), ("empty_zip", {})):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for k, v in members.items():
                z.writestr(k, v)
        out[name] = buf.getvalue()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo("GIF89a.txt")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"x"))
    out["tar"] = buf.getvalue() + b";"
    return out


@pytest.mark.parametrize("kind", sorted(_containers()))
@pytest.mark.parametrize("name", ["src/logo.gif", "src/notes.txt", "src/data.bin"])
def test_every_container_under_any_name_is_binary(repo, kind, name):
    repo.write(name, _containers()[kind])
    repo.approve(name)
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert "binary" in checks(rep)["signal"][0]["signals"]


def test_text_ar_archive_is_read_as_text_and_its_content_is_seen(repo):
    repo.write("src/lib.a", "!<arch>\nm.txt/          0           0     0     644     28        `\n" + CANARIES["email"])
    repo.approve("src/lib.a")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert checks(rep)["signal"][0]["signals"] == ["email"]


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "101", "x"])
def test_max_private_must_be_a_finite_percent(repo, value):
    code, _, err = repo.audit("--max-private", value)
    assert code == 2, err


def test_work_tree_name_ending_in_a_space_is_kept(tmp_path):
    r = Repo(tmp_path / "proj ")
    r.write("src/a.py", "print(1)\n")
    r.private_rules.append("src/")  # nothing public: the audit must see this repo, not a neighbour
    (tmp_path / "proj").mkdir()
    git(tmp_path / "proj", "init", "-q", "-b", "main")
    code, rep, err = r.audit("--max-private", "100")
    assert code in (0, 1), err
    assert rep["files"] == 4
    assert len(rep["audit_sha256"]) == 64


# ---- Codex round 6 ----

def test_replace_refs_are_refused(repo):
    repo.write("src/logo.bin", b"\x00binary")
    repo.approve("src/logo.bin")
    repo.audit("--max-private", "100")
    text = git(repo.root, "hash-object", "-w", "--stdin", input_text="plain text\n").strip()
    git(repo.root, "replace", blob(repo.root, "src/logo.bin"), text)
    r = subprocess.run([sys.executable, str(AUDIT), str(repo.root), "--rev", "HEAD", "--max-private", "100"],
                       capture_output=True, text=True)
    assert r.returncode == 2, r.stderr
    assert "refs/replace" in r.stderr


@pytest.mark.parametrize("line", ["private\t\treason", "public\tsrc/b.py\t{blob}\t\treason",
                                  "public\t\t{blob}\t-\treason", "public\tsrc/b.py\t{blob}\temail,\treason"])
def test_empty_or_malformed_journal_fields_are_refused(repo, line):
    # src/b.py has no other decision: the only possible error is the malformed field itself
    repo.write("src/b.py", "b\n")
    decisions(repo, {"src/a.py": "src/a.py"})
    text = (repo.root / ".github/repo-split.decisions").read_text()
    repo.write(".github/repo-split.decisions", text + line.format(blob=blob(repo.root, "src/b.py")) + "\n")
    code, _, err = run_audit(repo.root, "--max-private", "100")
    assert code == 2, err


def test_deny_grep_uses_the_c_locale_like_the_export(repo):
    import os
    repo.write(".github/repo-split.deny", "^..$\n")
    repo.write("src/ru.txt", "я\n")
    repo.approve("src/ru.txt")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert "deny_marker" in {s for f in checks(rep)["signal"] for s in f["signals"]}
    assert os.environ  # the audit sets LC_ALL=C itself, whatever the caller's locale


# ---- Codex round 7 ----

def test_journal_name_with_pathspec_magic_is_read_literally(repo):
    import os
    repo.write("src/b.py", "b\n")
    repo.private_rules += ["decisions", ":decisions"]
    decisions(repo, {"src/a.py": "src/a.py", "src/b.py": "src/b.py"})
    allow_all = (repo.root / ".github/repo-split.decisions").read_text()
    repo.write("decisions", allow_all)                                  # what "decisions" as a pathspec reads
    repo.write(":decisions", allow_all + "private\tsrc/b.py\tkept private\n")  # the journal actually named
    git(repo.root, "add", "-A")
    git(repo.root, "commit", "-q", "-m", "c")
    env = {**os.environ, "REPO_SPLIT_DECISIONS": "decisions"}
    r = subprocess.run([sys.executable, str(AUDIT), str(repo.root), "--rev", "HEAD", "--max-private", "100"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr  # control: the allow-all journal is clean
    env["REPO_SPLIT_DECISIONS"] = ":decisions"
    report = repo.root.parent / "magic.json"
    r = subprocess.run([sys.executable, str(AUDIT), str(repo.root), "--rev", "HEAD", "--max-private", "100",
                        "--report", str(report)], capture_output=True, text=True, env=env)
    assert r.returncode == 1, r.stderr
    assert [f["path"] for f in checks(json.loads(report.read_text()))["conflict"]] == ["src/b.py"]


def test_memory_error_while_unpacking_is_exit_2(repo):
    repo.write("src/d.gz", gzip.compress(b"x"))
    repo.approve("src/d.gz", "binary")
    repo.audit("--max-private", "100")
    r = run_patched(repo.root, "\n".join([
        "import gzip",
        "def boom(self, *a, **k):",
        "    raise MemoryError()",
        "gzip.GzipFile.read = boom",
    ]))
    assert r.returncode == 2, r.stderr


def test_python_without_lzma_is_exit_2(repo):
    repo.audit("--max-private", "100")
    r = run_patched(repo.root, "sys.modules['lzma'] = None")
    assert r.returncode == 2, r.stderr
    assert "lzma" in r.stderr


@pytest.mark.parametrize("kind", ["ar", "tar_as_gif"])
def test_canary_in_a_real_ar_or_tar_is_found_by_the_full_audit(repo, tmp_path, kind):
    """Even with binary accepted, private text inside a real archive stays a finding."""
    import shutil
    import tarfile
    work = tmp_path / "build"
    work.mkdir()
    (work / "m.txt").write_text(CANARIES["email"])
    if kind == "ar":
        if not shutil.which("ar"):
            pytest.skip("ar (binutils) is not installed")
        subprocess.run(["ar", "rc", "lib.a", "m.txt"], cwd=work, check=True)
        data, name = (work / "lib.a").read_bytes(), "src/lib.a"
    else:
        with tarfile.open(work / "t.tar", "w") as tf:
            tf.add(work / "m.txt", arcname="m.txt")
        data, name = (work / "t.tar").read_bytes(), "src/logo.gif"
    repo.write(name, data)
    repo.approve(name, "binary")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["signal"] == [{"check": "signal", "path": name, "signals": ["email"]}]


# ---- Codex round 8 ----

def test_python_without_zlib_is_exit_2(repo):
    repo.audit("--max-private", "100")
    r = run_patched(repo.root, "sys.modules['zlib'] = None")
    assert r.returncode == 2, r.stderr


def test_deeply_nested_gzip_is_a_tool_error_not_unreadable(repo):
    data = b"x"
    for _ in range(1100):
        data = gzip.compress(data)
    repo.write("src/deep.gz", data)
    repo.approve("src/deep.gz", "binary")
    code, _, err = repo.audit("--max-private", "100")
    assert code == 2, err


def test_signal_names_with_digits_can_be_accepted(repo):
    repo.write("src/hosts.md", CANARIES["ipv4_public"])
    repo.approve("src/hosts.md", "ipv4_public")
    code, _, err = repo.audit("--max-private", "100")
    assert code == 0, err


def test_recursion_error_inside_a_decoder_is_exit_2(repo):
    repo.write("src/d.gz", gzip.compress(b"x"))
    repo.approve("src/d.gz", "binary")
    repo.audit("--max-private", "100")
    r = run_patched(repo.root, "\n".join([
        "import gzip",
        "def deep(self, *a, **k):",
        "    raise RecursionError('maximum recursion depth exceeded')",
        "gzip.GzipFile.read = deep",
    ]))
    assert r.returncode == 2, r.stderr


# ---- Codex round 9 ----

def test_journal_name_that_is_a_directory_is_refused(repo):
    import os
    repo.write("decisions/00.tsv", "private\tsrc/\tall\n")
    repo.private_rules.append("decisions/")
    decisions(repo, {"src/a.py": "src/a.py"})
    git(repo.root, "add", "-A")
    git(repo.root, "commit", "-q", "-m", "c")
    for name in ("decisions/", "decisions"):
        r = subprocess.run([sys.executable, str(AUDIT), str(repo.root), "--rev", "HEAD", "--max-private", "100"],
                           capture_output=True, text=True, env={**os.environ, "REPO_SPLIT_DECISIONS": name})
        assert r.returncode == 2, (name, r.stderr)


def test_email_scan_is_linear_on_long_runs_of_letters():
    import importlib.util
    import re
    import time
    spec = importlib.util.spec_from_file_location("audit_mod", AUDIT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    rx = re.compile(mod.SIGNALS["email"])
    start = time.monotonic()
    assert rx.search("a" * 200_000) is None
    assert time.monotonic() - start < 2.0
    assert rx.search("x " + "boss" + "@demo-mail.example")


# ---- Codex round 10 ----

def test_comment_with_a_unicode_line_break_stays_a_comment(repo):
    repo.write("src/logo.bin", b"\x00")
    decisions(repo, {"src/a.py": "src/a.py"})
    text = (repo.root / ".github/repo-split.decisions").read_text()
    revoked = f"# revoked\x1cpublic\tsrc/logo.bin\t{blob(repo.root, 'src/logo.bin')}\tbinary\told decision\n"
    repo.write(".github/repo-split.decisions", text + revoked)
    code, rep, err = run_audit(repo.root, "--max-private", "100")
    assert code == 1, err
    assert [f["path"] for f in checks(rep)["unreviewed"]] == ["src/logo.bin"]


def test_reference_search_is_bounded_on_long_runs_of_slashes():
    import importlib.util
    import time
    spec = importlib.util.spec_from_file_location("audit_mod2", AUDIT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    deep = {"src/hidden/conf.py"}
    start = time.monotonic()
    assert mod.path_refs("/" * 400_000, deep, deep) == set()
    assert time.monotonic() - start < 2.0
    assert mod.path_refs("cat $ROOT/src/hidden/conf.py", deep, deep) == {"src/hidden/conf.py"}


# ---- Codex round 11 ----

def test_system_oserror_while_unpacking_is_exit_2(repo):
    repo.write("src/d.gz", gzip.compress(b"x"))
    repo.approve("src/d.gz", "binary,unreadable_archive")
    repo.audit("--max-private", "100")
    r = run_patched(repo.root, "\n".join([
        "import errno, gzip",
        "def nomem(self, *a, **k):",
        "    raise OSError(errno.ENOMEM, 'Cannot allocate memory')",
        "gzip.GzipFile.read = nomem",
    ]))
    assert r.returncode == 2, r.stderr


def test_corrupt_bz2_is_still_unreadable(repo):
    repo.write("src/d.bz2", b"BZh9 this is not a bzip2 stream")
    repo.approve("src/d.bz2", "binary")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["signal"][0]["signals"] == ["unreadable_archive"]


# ---- Codex round 12 ----

def test_export_list_ignores_replace_refs_under_any_base(repo, tmp_path):
    import os
    repo.audit("--max-private", "100")
    # a tree for src with one extra file, put in as a replacement under a custom base
    tree = git(repo.root, "rev-parse", "HEAD:src").strip()
    extra = git(repo.root, "hash-object", "-w", "--stdin", input_text="extra\n").strip()
    listing = git(repo.root, "ls-tree", tree) + f"100644 blob {extra}\textra.py\n"
    fake = git(repo.root, "mktree", input_text=listing).strip()
    git(repo.root, "update-ref", f"refs/custom/{tree}", fake)
    out = tmp_path / "list"
    out.mkdir()
    env = {**os.environ, "GIT_REPLACE_REF_BASE": "refs/custom/",
           "REPO_SPLIT_CONF": str(repo.root / ".github/repo-split.conf"),
           "REPO_SPLIT_DENY": str(repo.root / ".github/repo-split.deny")}
    assert git(repo.root, "-c", "core.useReplaceRefs=true", "ls-tree", "--name-only", "HEAD:src") != ""
    r = subprocess.run([str(AUDIT.parent / "export.sh"), "list", "HEAD", str(out)], cwd=repo.root, env=env,
                       capture_output=True)
    assert r.returncode == 0, r.stderr
    public = set((out / "public").read_bytes().split(b"\0")) - {b""}
    assert public == {b"src/a.py"}


def test_runtime_error_inside_a_decoder_is_exit_2(repo):
    repo.write("src/d.gz", gzip.compress(b"x"))
    repo.approve("src/d.gz", "binary,unreadable_archive")
    repo.audit("--max-private", "100")
    r = run_patched(repo.root, "\n".join([
        "import gzip",
        "def broken(self, *a, **k):",
        "    raise RuntimeError('internal decoder failure')",
        "gzip.GzipFile.read = broken",
    ]))
    assert r.returncode == 2, r.stderr


def test_encrypted_zip_member_is_unreadable(repo):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("x.txt", "secret")
    data = bytearray(buf.getvalue())
    cd = data.rindex(b"PK\x01\x02")
    data[cd + 8] |= 0x1  # general purpose flag, bit 0: encrypted
    repo.write("src/e.zip", bytes(data))
    repo.approve("src/e.zip", "binary")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["signal"][0]["signals"] == ["unreadable_archive"]


# ---- Codex round 13 ----

def test_export_list_from_a_subdirectory_uses_root_paths(repo, tmp_path):
    import os
    repo.write("src/hidden/x.py", "x\n")
    repo.audit("--max-private", "100")
    out = tmp_path / "list"
    out.mkdir()
    env = {**os.environ, "REPO_SPLIT_CONF": str(repo.root / ".github/repo-split.conf"),
           "REPO_SPLIT_DENY": str(repo.root / ".github/repo-split.deny")}
    r = subprocess.run([str(AUDIT.parent / "export.sh"), "list", "HEAD", str(out)], cwd=repo.root / "src", env=env,
                       capture_output=True)
    assert r.returncode == 0, r.stderr
    public = set((out / "public").read_bytes().split(b"\0")) - {b""}
    assert public == {b"src/a.py"}  # root paths, and EXCLUDE=src/hidden still applied


# ---- Codex round 14 ----

@pytest.mark.parametrize("var", ["GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS",
                                 "GIT_ICASE_PATHSPECS"])
def test_pathspec_environment_does_not_change_the_public_set(repo, tmp_path, var):
    import os
    repo.write("src/hidden/x.py", "x\n")
    repo.audit("--max-private", "100")
    out = tmp_path / "list"
    out.mkdir()
    env = {**os.environ, var: "1", "REPO_SPLIT_CONF": str(repo.root / ".github/repo-split.conf"),
           "REPO_SPLIT_DENY": str(repo.root / ".github/repo-split.deny")}
    r = subprocess.run([str(AUDIT.parent / "export.sh"), "list", "HEAD", str(out)], cwd=repo.root, env=env,
                       capture_output=True)
    assert r.returncode == 0, r.stderr
    assert set((out / "public").read_bytes().split(b"\0")) - {b""} == {b"src/a.py"}
    r = subprocess.run([sys.executable, str(AUDIT), str(repo.root), "--rev", "HEAD", "--max-private", "100"],
                       capture_output=True, text=True, env={**os.environ, var: "1"})
    assert r.returncode == 0, r.stderr


def test_private_file_naming_another_private_file_is_not_openable(repo):
    repo.write("src/hidden/run.sh", "python src/hidden/conf.py\n")
    repo.write("src/hidden/main.py", "from src.hidden import conf\n")
    repo.write("src/hidden/__init__.py", "")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 0
    assert "src/hidden/conf.py" in rep["could_open"]
    assert "src/hidden/run.sh" not in rep["could_open"]
    assert "src/hidden/main.py" not in rep["could_open"]


def test_importlib_and_dunder_import_of_a_private_module_depend(repo):
    repo.write("src/hidden/__init__.py", "")
    repo.write("src/dyn.py", "import importlib\nm = importlib.import_module('src.hidden.conf')\n")
    repo.write("src/dyn2.py", "m = __import__('src.hidden.conf')\n")
    repo.approve("src/dyn.py")
    repo.approve("src/dyn2.py")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert {f["path"] for f in checks(rep)["depends"]} == {"src/dyn.py", "src/dyn2.py"}


def test_python_file_with_a_bad_escape_gives_no_warning(repo):
    repo.write("src/re_old.py", "import re\nP = re.compile('\\d+')\n")
    repo.approve("src/re_old.py")
    code, _, err = repo.audit("--max-private", "100")
    assert code == 0, err
    assert "SyntaxWarning" not in err


def test_a_used_up_budget_is_not_read_as_no_limit():
    import importlib.util
    import io
    import re
    import zipfile
    spec = importlib.util.spec_from_file_location("audit_mod3", AUDIT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    big = gzip.compress(b"\0" * 1_000_000)
    nested = io.BytesIO()
    with zipfile.ZipFile(nested, "w", zipfile.ZIP_STORED) as z:
        z.writestr("member.bin", b"x" * 1002)  # 2 bytes over the budget left: it becomes -2, read(-1)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("a.zip", nested.getvalue())  # leaves the shared budget negative
        z.writestr("b.gz", big)  # its sibling: read(negative) would unpack all of it
    read = []
    real = mod.gzip.GzipFile.read

    def spy(self, size=-1):
        out = real(self, size)
        read.append(len(out))
        return out
    mod.gzip.GzipFile.read = spy
    try:
        found = mod.signals_of("pack.zip", buf.getvalue(), {"x": re.compile("never")}, [len(nested.getvalue()) + len(big) + 1000])
    finally:
        mod.gzip.GzipFile.read = real
    assert "archive_too_big" in found
    assert max(read, default=0) <= 1001

def test_broken_gzip_after_a_used_up_budget_stays_unreadable(repo):
    import io
    import zipfile
    nested = io.BytesIO()
    with zipfile.ZipFile(nested, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("huge.bin", b"\0" * (64 * 1024 * 1024 + 10))  # over the whole budget
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w", zipfile.ZIP_STORED) as z:
        z.writestr("a.zip", nested.getvalue())
        z.writestr("b.gz", b"\x1f\x8b not really gzip")
    repo.write("src/pack.zip", outer.getvalue())
    repo.approve("src/pack.zip", "binary,archive_too_big")
    code, rep, _ = repo.audit("--max-private", "100")
    assert code == 1
    assert "unreadable_archive" in checks(rep)["signal"][0]["signals"]


def test_too_deep_private_python_is_only_left_out_of_could_open(repo):
    repo.write("src/hidden/generated.py", "x = " + "1+" * 10000 + "1\n")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 0, err
    assert "src/hidden/generated.py" not in rep["could_open"]


def test_private_test_importing_too_deep_python_is_only_left_out(repo):
    repo.write("src/hidden/generated.py", "x = " + "1+" * 10000 + "1\n")
    repo.write("src/hidden/test_dyn.py", "__import__('src.hidden.generated')\n")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 0, err
    assert "src/hidden/test_dyn.py" not in rep["tests_could_open"]


def test_parser_stack_overflow_in_private_python_is_only_left_out(repo):
    repo.write("src/hidden/gen.py", "x=" + "-" * 10000 + "1\n")
    repo.write("src/hidden/test_gen.py", "__import__('src.hidden.gen')\n")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 0, err
    assert "src/hidden/gen.py" not in rep["could_open"]
    assert "src/hidden/test_gen.py" not in rep["tests_could_open"]


def test_private_test_importing_a_submodule_is_not_read_as_a_file(repo):
    sub = repo.root / "vendor.py"  # an embedded repository: `git add -A` records it as a gitlink
    sub.mkdir()
    git(sub, "init", "-q", "-b", "main")
    git(sub, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "s")
    repo.private_rules.append("vendor.py")
    repo.write("src/hidden/test_dyn.py", "__import__('vendor')\n")
    code, rep, err = repo.audit("--max-private", "100")
    assert git(repo.root, "ls-tree", "HEAD", "vendor.py").startswith("160000")
    assert code == 0, err


def test_a_method_named_import_module_is_not_an_import(repo):
    repo.write("src/loader.py", "loader.import_module('src.hidden.conf')\n")
    repo.approve("src/loader.py")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 0, err


def test_accepted_dependency_holds_for_its_blob_and_that_private_path_only(repo):
    """Ложную зависимость снимает только решение depends на точный blob и точный закрытый путь;
    другая ссылка того же файла остаётся, изменённый файл требует решения снова."""
    repo.write("roster.yaml", "agents: [secret-note]\n")
    repo.private_rules.append("roster.yaml")
    repo.write("src/run.sh", "cat roster.yaml\ncat src/hidden/conf.py\n")
    repo.approve("src/run.sh")
    repo.accepted.append(("src/run.sh", "roster.yaml"))
    code, rep, err = repo.audit("--max-private", "100")
    assert {f["path"]: f["private"] for f in checks(rep)["depends"]} == {"src/run.sh": ["src/hidden/conf.py"]}, err
    # файл изменился: решение было на прежний blob — зависимость снова видна
    lines = (repo.root / ".github/repo-split.decisions").read_text()
    repo.write("src/run.sh", "cat roster.yaml\ncat src/hidden/conf.py\necho changed\n")
    repo.write(".github/repo-split.decisions", lines)
    git(repo.root, "add", "-A")
    git(repo.root, "commit", "-q", "-m", "change")
    report = repo.root.parent / "report2.json"
    subprocess.run([sys.executable, str(AUDIT), str(repo.root), "--rev", "HEAD", "--report", str(report),
                    "--max-private", "100"], capture_output=True, text=True)
    rep2 = json.loads(report.read_text())
    assert {f["path"]: f["private"] for f in checks(rep2)["depends"]} == {
        "src/run.sh": ["roster.yaml", "src/hidden/conf.py"]}


def test_depends_decision_needs_a_reason_and_no_duplicate(repo):
    repo.write("roster.yaml", "x\n")
    repo.private_rules.append("roster.yaml")
    repo.write("src/run.sh", "cat roster.yaml\n")
    repo.approve("src/run.sh")
    repo.accepted += [("src/run.sh", "roster.yaml"), ("src/run.sh", "roster.yaml")]
    code, _, err = repo.audit("--max-private", "100")
    assert code == 2 and "second depends decision" in err
    repo.accepted = []
    b = blob(repo.root, "src/run.sh")
    lines = [f"private\t{r}\ttest rule" for r in repo.private_rules]
    lines += [f"public\t{p}\t{blob(repo.root, p)}\t{s}\tread" for p, s in repo.public.items()]
    lines.append(f"depends\tsrc/run.sh\t{b}\troster.yaml\t ")
    repo.write(".github/repo-split.decisions", "\n".join(lines) + "\n")
    git(repo.root, "add", "-A")
    git(repo.root, "commit", "-q", "-m", "c")
    r = subprocess.run([sys.executable, str(AUDIT), str(repo.root), "--rev", "HEAD", "--report",
                        str(repo.root.parent / "r.json")], capture_output=True, text=True)
    assert r.returncode == 2 and "reason required" in r.stderr


def test_depends_decision_is_per_open_path_and_never_removes_an_ambiguous_name(tmp_path):
    """Codex, круг 1 на #881: под PREFIX=app имя cfg/key означает и cfg/key, и app/cfg/key —
    решение его не снимает. Решение для одного открытого файла не снимает ту же ссылку
    у другого файла с тем же blob."""
    r = Repo(tmp_path / "amb")
    r.write(".github/repo-split.conf", CONF.replace("PREFIX=.", "PREFIX=app").replace(
        "INCLUDE=src", "INCLUDE=run.sh\nINCLUDE=one.sh\nINCLUDE=two.sh").replace("EXCLUDE=src/hidden\n", ""))
    r.write("cfg/key", "k1\n")
    r.write("app/cfg/key", "k2\n")
    r.write("app/run.sh", "cat ../cfg/key\ncat cfg/key\n")
    r.write("roster.yaml", "x\n")
    r.write("app/one.sh", "cat ../roster.yaml\n")
    r.write("app/two.sh", "cat ../roster.yaml\n")
    r.private_rules = [".github/", "cfg/", "app/cfg/", "roster.yaml"]
    lines = [f"private\t{p}\ttest rule" for p in r.private_rules]
    for dst in ("run.sh", "one.sh", "two.sh"):
        lines.append(f"public\t{dst}\t{blob(r.root, 'app/' + dst)}\t-\tread")
    lines.append(f"depends\trun.sh\t{blob(r.root, 'app/run.sh')}\tcfg/key\tconfirmed one")
    lines.append(f"depends\tone.sh\t{blob(r.root, 'app/one.sh')}\troster.yaml\tconfirmed")
    r.write(".github/repo-split.decisions", "\n".join(lines) + "\n")
    git(r.root, "add", "-A")
    git(r.root, "commit", "-q", "-m", "c")
    report = tmp_path / "amb.json"
    p = subprocess.run([sys.executable, str(AUDIT), str(r.root), "--rev", "HEAD", "--report", str(report),
                        "--max-private", "100"], capture_output=True, text=True)
    rep = json.loads(report.read_text())
    dep = {f["path"]: f["private"] for f in checks(rep).get("depends", [])}
    assert "cfg/key" in dep.get("run.sh", []), (p.stderr, rep)
    assert dep.get("two.sh") == ["roster.yaml"] and "one.sh" not in dep, (p.stderr, rep)


def test_depends_decision_lapses_when_its_name_now_means_another_private_file(tmp_path):
    """Codex, круг 2 на #881: решение про закрытый cfg/key не снимает ссылку, когда cfg/key
    удалён, а то же имя под PREFIX=app теперь означает app/cfg/key (blob скрипта тот же).
    Решение, записанное полным путём app/cfg/key, снимает короткое имя, пока оно однозначно."""
    def run(name, files, decided):
        r = Repo(tmp_path / name)
        r.write(".github/repo-split.conf", CONF.replace("PREFIX=.", "PREFIX=app").replace(
            "INCLUDE=src", "INCLUDE=run.sh").replace("EXCLUDE=src/hidden\n", ""))
        for path in files:
            r.write(path, "k\n")
        r.write("app/run.sh", "cat cfg/key\n")
        rules = [".github/", "cfg/", "app/cfg/"]
        lines = [f"private\t{p}\ttest rule" for p in rules]
        b = blob(r.root, "app/run.sh")
        lines.append(f"public\trun.sh\t{b}\t-\tread")
        lines.append(f"depends\trun.sh\t{b}\t{decided}\tconfirmed")
        r.write(".github/repo-split.decisions", "\n".join(lines) + "\n")
        git(r.root, "add", "-A")
        git(r.root, "commit", "-q", "-m", "c")
        report = tmp_path / f"{name}.json"
        p = subprocess.run([sys.executable, str(AUDIT), str(r.root), "--rev", "HEAD", "--report", str(report),
                            "--max-private", "100"], capture_output=True, text=True)
        rep = json.loads(report.read_text())
        return {f["path"]: f["private"] for f in checks(rep).get("depends", [])}, p.stderr
    dep, err = run("moved", ["app/cfg/key"], "cfg/key")
    assert dep.get("run.sh") == ["cfg/key"], err
    dep, err = run("full", ["app/cfg/key"], "app/cfg/key")
    assert "run.sh" not in dep, err
    dep, err = run("same", ["cfg/key"], "cfg/key")
    assert "run.sh" not in dep, err


def _audit_mapped(r: Repo, public: dict[str, str], tmp_path: Path) -> tuple[int, dict, str]:
    """Audit with decisions for open paths whose blobs come from their (mapped) sources."""
    lines = [f"private\t{p}\ttest rule" for p in r.private_rules]
    lines += [f"public\t{dst}\t{blob(r.root, src)}\t-\tread by a reviewer" for dst, src in public.items()]
    r.write(".github/repo-split.decisions", "\n".join(lines) + "\n")
    git(r.root, "add", "-A")
    git(r.root, "commit", "-q", "-m", "c")
    report = tmp_path / "mapped.json"
    p = subprocess.run([sys.executable, str(AUDIT), str(r.root), "--rev", "HEAD", "--report", str(report),
                        "--max-private", "100"], capture_output=True, text=True)
    return p.returncode, (json.loads(report.read_text()) if report.exists() else {}), p.stderr


def test_public_copy_replacing_a_private_original_is_not_a_conflict_but_references_still_depend(tmp_path):
    """INCLUDE=public/roster.yaml:roster.yaml puts the reviewed copy where the private roster.yaml was:
    the exact private rule is not a conflict. A reference to roster.yaml stays `depends`: whether it
    reaches the copy cannot be read from the text (Codex, rounds 1-11 on #871)."""
    r = Repo(tmp_path / "priv")
    r.write(".github/repo-split.conf", CONF.replace("INCLUDE=src", "INCLUDE=src\nINCLUDE=public/roster.yaml:roster.yaml"))
    r.write("roster.yaml", "agents: [secret-note]\n")
    r.write("public/roster.yaml", "agents: []\n")
    r.write("src/a.py", "ROSTER = 'roster.yaml'\n")
    r.write("src/hidden/conf.py", "DB = 1\n")
    r.private_rules += ["roster.yaml"]
    code, rep, err = _audit_mapped(r, {"src/a.py": "src/a.py", "roster.yaml": "public/roster.yaml"}, tmp_path)
    assert not checks(rep).get("conflict"), (err, rep)
    assert {f["path"]: f["private"] for f in checks(rep).get("depends", [])} == {"src/a.py": ["roster.yaml"]}, (err, rep)


def test_prefix_copy_covers_only_the_name_it_occupies(tmp_path):
    """Codex на #871: PREFIX=app, закрытый app/settings.py, копия занимает только settings.py.
    import settings и 'settings.py' ведут к копии; import app.settings и 'app/settings.py' — нет."""
    r = Repo(tmp_path / "pp")
    r.write(".github/repo-split.conf", CONF.replace("PREFIX=.", "PREFIX=app").replace(
        "INCLUDE=src", "INCLUDE=src\nINCLUDE=public/settings.py:settings.py").replace("EXCLUDE=src/hidden\n", ""))
    r.write("app/settings.py", "TOKEN = 1\n")
    r.write("app/public/settings.py", "TOKEN = 0\n")
    r.write("app/src/ok.py", "import settings\n")  # a text path under PREFIX: see the round-5 test
    r.write("app/src/bad.py", "import app.settings\nPATH = 'app/settings.py'\n")
    r.private_rules = [".github/", "app/settings.py"]
    code, rep, err = _audit_mapped(r, {"src/ok.py": "app/src/ok.py", "src/bad.py": "app/src/bad.py",
                                       "settings.py": "app/public/settings.py"}, tmp_path)
    dep = {f["path"]: f["private"] for f in checks(rep).get("depends", [])}
    # Codex, круги 5-6: под PREFIX копия не снимает ни одной ссылки — раскладки в разных
    # координатах, поэтому и import settings в ok.py остаётся зависимостью
    assert dep == {"src/bad.py": ["app/settings.py"], "src/ok.py": ["app/settings.py"]}, (err, rep)


def test_directory_rule_over_the_replaced_path_still_conflicts(tmp_path):
    r = Repo(tmp_path / "priv")
    r.write(".github/repo-split.conf", CONF.replace("INCLUDE=src", "INCLUDE=src\nINCLUDE=public/x.yaml:cfg/x.yaml"))
    r.write("cfg/x.yaml", "secret: 1\n")
    r.write("public/x.yaml", "secret: 0\n")
    r.write("src/a.py", "print('open')\n")
    r.write("src/hidden/conf.py", "DB = 1\n")
    r.private_rules += ["cfg/", "cfg/x.yaml"]
    r.approve("src/a.py")
    code, rep, err = r.audit("--max-private", "100")
    assert any(f["path"] == "cfg/x.yaml" and f["rule"] == "cfg/" for f in checks(rep).get("conflict", []))


def test_reference_to_a_private_file_without_a_public_copy_still_depends(tmp_path):
    r = Repo(tmp_path / "priv")
    r.write(".github/repo-split.conf", CONF.replace("INCLUDE=src", "INCLUDE=src\nINCLUDE=public/roster.yaml:roster.yaml"))
    r.write("roster.yaml", "agents: [secret-note]\n")
    r.write("public/roster.yaml", "agents: []\n")
    r.write("src/a.py", "ROSTER = 'roster.yaml'\nCONF = 'src/hidden/conf.py'\n")
    r.write("src/hidden/conf.py", "DB = 1\n")
    r.private_rules += ["roster.yaml"]
    code, rep, err = _audit_mapped(r, {"src/a.py": "src/a.py", "roster.yaml": "public/roster.yaml"}, tmp_path)
    dep = checks(rep).get("depends", [])
    assert [f["private"] for f in dep] == [["roster.yaml", "src/hidden/conf.py"]], (err, rep)


def test_same_named_public_module_elsewhere_does_not_hide_a_private_import(tmp_path):
    """Codex, круг 2 на #871: открытый tests/local_config.py не закрывает import local_config
    в src/main.py, если рядом лежит закрытый src/local_config.py без открытой копии."""
    r = Repo(tmp_path / "same")
    r.write(".github/repo-split.conf", CONF.replace("INCLUDE=src", "INCLUDE=src\nINCLUDE=tests") + "EXCLUDE=src/local_config.py\n")
    r.write("src/main.py", "import local_config\n")
    r.write("src/hidden/conf.py", "DB = 1\n")
    r.write("src/local_config.py", "TOKEN = 1\n")
    r.write("tests/local_config.py", "TOKEN = 0\n")
    r.private_rules += ["src/local_config.py"]
    code, rep, err = _audit_mapped(r, {"src/main.py": "src/main.py", "tests/local_config.py": "tests/local_config.py"},
                                   tmp_path)
    dep = {f["path"]: f["private"] for f in checks(rep).get("depends", [])}
    assert dep == {"src/main.py": ["src/local_config.py"]}, (err, rep)


def test_relative_import_is_resolved_from_the_open_place_of_the_file(tmp_path):
    """Codex, круг 3 на #871: PREFIX=app, pkg/main.py открыт из app/pkg/main.py, а открытая копия
    app/pkg/config.py (из app/app/pkg/config.py) лежит в другом месте. `from . import config`
    в открытой раскладке ищет pkg/config.py, которого нет: зависимость от закрытого остаётся."""
    r = Repo(tmp_path / "rel")
    r.write(".github/repo-split.conf", CONF.replace("PREFIX=.", "PREFIX=app").replace(
        "INCLUDE=src", "INCLUDE=pkg/main.py\nINCLUDE=app/pkg/config.py").replace("EXCLUDE=src/hidden\n", ""))
    r.write("app/pkg/main.py", "from . import config\n")
    r.write("app/pkg/config.py", "TOKEN = 1\n")
    r.write("app/app/pkg/config.py", "TOKEN = 0\n")
    r.private_rules = [".github/", "app/pkg/config.py"]
    code, rep, err = _audit_mapped(r, {"pkg/main.py": "app/pkg/main.py",
                                       "app/pkg/config.py": "app/app/pkg/config.py"}, tmp_path)
    dep = {f["path"]: f["private"] for f in checks(rep).get("depends", [])}
    assert dep == {"pkg/main.py": ["app/pkg/config.py"]}, (err, rep)


def test_one_import_open_resolution_does_not_vouch_for_another(tmp_path):
    """Codex, круг 4 на #871: рядом с `from . import config` стоит `import app.pkg.config`.
    Открытое разрешение абсолютного импорта не снимает зависимость относительного:
    каждый импорт сверяется со своим же разрешением из открытого места."""
    r = Repo(tmp_path / "pair")
    r.write(".github/repo-split.conf", CONF.replace("PREFIX=.", "PREFIX=app").replace(
        "INCLUDE=src", "INCLUDE=pkg/main.py\nINCLUDE=app/pkg/config.py").replace("EXCLUDE=src/hidden\n", ""))
    r.write("app/pkg/main.py", "from . import config\nimport app.pkg.config\n")
    r.write("app/pkg/config.py", "TOKEN = 1\n")
    r.write("app/app/pkg/config.py", "TOKEN = 0\n")
    r.private_rules = [".github/", "app/pkg/config.py"]
    code, rep, err = _audit_mapped(r, {"pkg/main.py": "app/pkg/main.py",
                                       "app/pkg/config.py": "app/app/pkg/config.py"}, tmp_path)
    dep = {f["path"]: f["private"] for f in checks(rep).get("depends", [])}
    assert "app/pkg/config.py" in dep.get("pkg/main.py", []), (err, rep)


def test_text_path_under_prefix_keeps_the_dependency(tmp_path):
    """Codex, круг 5 на #871: PREFIX=app, закрытый app/roster.yaml, открытая копия app/roster.yaml
    (из app/app/roster.yaml). app/src/a.sh читает ../../app/roster.yaml: после выгрузки путь
    выходит за корень открытого репо. Под PREFIX текстовый путь копией не снимается."""
    r = Repo(tmp_path / "txt")
    r.write(".github/repo-split.conf", CONF.replace("PREFIX=.", "PREFIX=app").replace(
        "INCLUDE=src", "INCLUDE=src\nINCLUDE=app/roster.yaml").replace("EXCLUDE=src/hidden\n", ""))
    r.write("app/roster.yaml", "agents: [secret-note]\n")
    r.write("app/app/roster.yaml", "agents: []\n")
    r.write("app/src/a.sh", "cat ../../app/roster.yaml\n")
    r.private_rules = [".github/", "app/roster.yaml"]
    code, rep, err = _audit_mapped(r, {"src/a.sh": "app/src/a.sh", "app/roster.yaml": "app/app/roster.yaml"},
                                   tmp_path)
    dep = {f["path"]: f["private"] for f in checks(rep).get("depends", [])}
    assert dep == {"src/a.sh": ["app/roster.yaml"]}, (err, rep)


def test_moved_file_text_path_keeps_the_dependency(tmp_path):
    """Круг 5 на #871: без PREFIX файл, сдвинутый INCLUDE src:dst, разрешает относительные пути
    из другого места — имя заменённого файла в нём остаётся ссылкой на закрытый оригинал."""
    r = Repo(tmp_path / "mv")
    r.write(".github/repo-split.conf", CONF.replace(
        "INCLUDE=src", "INCLUDE=src\nINCLUDE=public/roster.yaml:roster.yaml\nINCLUDE=public/run.sh:bin/run.sh"))
    r.write("roster.yaml", "agents: [secret-note]\n")
    r.write("public/roster.yaml", "agents: []\n")
    r.write("public/run.sh", "cat ../roster.yaml\n")
    r.write("src/hidden/conf.py", "DB = 1\n")
    r.private_rules += ["roster.yaml"]
    code, rep, err = _audit_mapped(r, {"roster.yaml": "public/roster.yaml", "bin/run.sh": "public/run.sh"}, tmp_path)
    dep = {f["path"]: f["private"] for f in checks(rep).get("depends", [])}
    assert dep == {"bin/run.sh": ["roster.yaml"]}, (err, rep)


def test_moved_script_import_keeps_the_dependency(tmp_path):
    """Codex, круг 6 на #871: src/main.py открыт как bin/main.py и делает import local_config.
    Закрытый src/local_config.py заменён копией на том же пути, но из bin/ модуль не найдётся:
    в сдвинутом файле импорт заменённого файла остаётся зависимостью."""
    r = Repo(tmp_path / "mvimp")
    r.write(".github/repo-split.conf", CONF.replace(
        "INCLUDE=src", "INCLUDE=src/main.py:bin/main.py\nINCLUDE=public/local_config.py:src/local_config.py"))
    r.write("src/main.py", "import local_config\n")
    r.write("src/local_config.py", "TOKEN = 1\n")
    r.write("public/local_config.py", "TOKEN = 0\n")
    r.write("src/hidden/conf.py", "DB = 1\n")
    r.private_rules += ["src/local_config.py", "src/main.py", "src/hidden/"]
    code, rep, err = _audit_mapped(r, {"bin/main.py": "src/main.py",
                                       "src/local_config.py": "public/local_config.py"}, tmp_path)
    dep = {f["path"]: f["private"] for f in checks(rep).get("depends", [])}
    assert dep == {"bin/main.py": ["src/local_config.py"]}, (err, rep)


def test_windows_path_and_aliased_sys_path_keep_the_dependency(tmp_path):
    """Codex, круг 9 на #871: r"C:\\work\\private\\roster.yaml" — целый путь, хвост которого
    совпадает с заменённым именем; `from sys import path` + path.insert уводит импорт.
    Оба остаются зависимостью."""
    r = Repo(tmp_path / "win")
    r.write(".github/repo-split.conf", CONF.replace("INCLUDE=src", "INCLUDE=src\nINCLUDE=public/roster.yaml:roster.yaml"
                                                    "\nINCLUDE=public/local_config.py:local_config.py"))
    r.write("roster.yaml", "agents: [secret-note]\n")
    r.write("public/roster.yaml", "agents: []\n")
    r.write("local_config.py", "TOKEN = 1\n")
    r.write("public/local_config.py", "TOKEN = 0\n")
    r.write("src/win.py", 'open(r"C:\\work\\private\\roster.yaml")\n')
    r.write("src/alias.py", 'from sys import path\npath.insert(0, "../private")\nimport local_config\n')
    r.write("src/hidden/conf.py", "DB = 1\n")
    r.private_rules += ["roster.yaml", "local_config.py"]
    pub = {"src/win.py": "src/win.py", "src/alias.py": "src/alias.py",
           "roster.yaml": "public/roster.yaml", "local_config.py": "public/local_config.py"}
    code, rep, err = _audit_mapped(r, pub, tmp_path)
    dep = {f["path"]: f["private"] for f in checks(rep).get("depends", [])}
    assert dep == {"src/win.py": ["roster.yaml"], "src/alias.py": ["local_config.py"]}, (err, rep)



@pytest.mark.parametrize("open_path,content,kind", [
    ("src/services.xml", r'<service class="App\Closed\Svc"/>', "class"),
    ("src/use.php", r'<?php use App\Closed\Svc;', "interface"),
    ("src/escaped.yaml", r'class: "\\App\\Closed\\Svc"', "trait"),
    ("src/enum.xml", r'<service class="\App\Closed\Svc"/>', "enum"),
])
def test_private_php_class_reference_depends(repo, open_path, content, kind):
    repo.write("src/hidden/Svc.php", r'<?php namespace App\Closed; ' + kind + ' Svc {}')
    repo.write(open_path, content)
    repo.approve(open_path)
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert {f["path"]: f["private"] for f in checks(rep)["depends"]}[open_path] == ["src/hidden/Svc.php"]


@pytest.mark.parametrize("constructor,template", [
    ("TwigFunction", "{% if hw_fn() %}{% endif %}"),
    ("TwigFilter", "{{ value|hw_filter }}"),
])
def test_private_twig_extension_depends(repo, constructor, template):
    name = "hw_fn" if constructor == "TwigFunction" else "hw_filter"
    repo.write("src/hidden/Extension.php", f'<?php new {constructor}("{name}", $cb);')
    repo.write("src/view.twig", template)
    repo.approve("src/view.twig")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert {f["path"]: f["private"] for f in checks(rep)["depends"]}["src/view.twig"] == ["src/hidden/Extension.php"]


def test_relative_xml_import_depends(repo):
    repo.write(".github/repo-split.conf", CONF + "EXCLUDE=src/returns.xml\n")
    repo.private_rules.append("src/returns.xml")
    repo.write("src/returns.xml", "<services/>")
    repo.write("src/services.xml", '<import resource="returns.xml"/>')
    repo.approve("src/services.xml")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert {f["path"]: f["private"] for f in checks(rep)["depends"]}["src/services.xml"] == ["src/returns.xml"]


@pytest.mark.parametrize("statement", [
    r"use Foo\Namespace;",
    r"return $namespace;",
    r"$obj->namespace;",
    r"Foo::NAMESPACE;",
], ids=["use-name", "variable", "property", "constant"])
def test_php_namespace_word_does_not_reset_declaration_namespace(repo, statement):
    repo.write("src/hidden/Secret.php", r"<?php namespace App\Closed; " + statement + " class Secret {}")
    repo.write("src/services.xml", r'<service class="App\Closed\Secret"/>')
    repo.approve("src/services.xml")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/Secret.php"]


@pytest.mark.parametrize("source", [
    r"<?php namespace App\Closed; function f(Secret $s) {}",
    r"<?php namespace App; new Closed\Secret();",
    r"<?php namespace Other; use App\Closed as C; new C\Secret();",
    r"<?php namespace Other; use App\Closed\Secret as S; new S();",
], ids=["same-namespace", "relative", "namespace-alias", "class-alias"])
def test_php_resolved_class_depends(repo, source):
    repo.write("src/hidden/Secret.php", r"<?php namespace App\Closed; class Secret {}")
    repo.write("src/use.php", source)
    repo.approve("src/use.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/Secret.php"]


def test_php_unindexed_short_name_and_comment_do_not_depend(repo):
    repo.write("src/hidden/Secret.php", r"<?php namespace App\Closed; class Secret {}")
    repo.write("src/use.php", "<?php namespace App\\Closed; new Other(); // Secret\n $s = 'Secret';")
    repo.approve("src/use.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 0, err
    assert "depends" not in checks(rep)


def test_php_class_in_attribute_depends(repo):
    repo.write("src/hidden/Secret.php", r"<?php namespace App; class Secret {}")
    repo.write("src/use.php", r"<?php namespace App; #[Secret()] class OpenClass {}")
    repo.approve("src/use.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/Secret.php"]


def test_php_fully_qualified_name_in_comment_is_not_a_reference(repo):
    repo.write("src/hidden/Secret.php", r"<?php namespace App\Closed; class Secret {}")
    repo.write("src/use.php", "<?php // App\\Closed\\Secret\n $s = 'App\\Closed\\Secret';")
    repo.approve("src/use.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 0, err
    assert "depends" not in checks(rep)


def test_php_relative_name_does_not_match_an_unrelated_global_name(repo):
    repo.write("src/hidden/Secret.php", r"<?php namespace Closed; class Secret {}")
    repo.write("src/use.php", r"<?php namespace App; new Closed\Secret();")
    repo.approve("src/use.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 0, err
    assert "depends" not in checks(rep)


def test_php_names_do_not_match_a_longer_name(repo):
    repo.write("src/hidden/Svc.php", r'<?php namespace App\Closed; class Svc {}')
    repo.write("src/hidden/Other.php", r'<?php namespace App\Closed; class Other {}')
    repo.write("src/services.xml", r'<service class="App\Closed\SvcService"/><service class="App\Closed\Other"/>')
    repo.approve("src/services.xml")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/Other.php"]


def test_duplicate_private_declarations_depend_on_each(repo):
    repo.write("src/hidden/One.php", r'<?php namespace App\Closed; class Svc {}')
    repo.write("src/hidden/Two.php", r'<?php namespace App\Closed; class Svc {}')
    repo.write("src/services.xml", r'<service class="App\Closed\Svc"/>')
    repo.approve("src/services.xml")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/One.php", "src/hidden/Two.php"]


def test_only_private_php_declarations_are_indexed(repo):
    repo.write("src/Open.php", r'<?php namespace App\Closed; class Svc {}')
    repo.write("src/hidden/Other.php", r'<?php namespace App\Closed; class Other {}')
    repo.write("src/services.xml", r'<service class="App\Closed\Svc"/><service class="App\Closed\Other"/>')
    repo.approve("src/Open.php")
    repo.approve("src/services.xml")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert {f["path"]: f["private"] for f in checks(rep)["depends"]} == {"src/services.xml": ["src/hidden/Other.php"]}


@pytest.mark.parametrize("other", ["src/hidden/tests/Stub.php", "src/Open.php"])
def test_php_duplicate_and_unique_test_class(repo, other):
    declaration = r'<?php namespace App\Closed; class Svc {}'
    repo.write("src/hidden/Svc.php", declaration)
    repo.write(other, declaration)
    repo.write("src/hidden/tests/Only.php", r'<?php namespace App\Closed; class Only {}')
    repo.write("src/use.php", r'<?php use App\Closed\Svc; use App\Closed\Only;')
    if other == "src/Open.php":
        repo.approve(other)
    repo.approve("src/use.php")
    code, rep, err = repo.audit("--max-private", "100")
    # A stub in a test directory does not hide the real private class; an open class does.
    # A class declared only in tests serves no code outside tests (a stub of a vendor class).
    if other == "src/Open.php":
        assert code == 0, err
        assert "depends" not in checks(rep)
    else:
        assert code == 1, err
        assert checks(rep)["depends"][0]["private"] == ["src/hidden/Svc.php"]


@pytest.mark.parametrize("directory", ["vendor", "node_modules"])
def test_third_party_php_and_twig_are_not_indexed(repo, directory):
    repo.write(f"src/hidden/{directory}/Lib.php", r"<?php namespace Lib; class Svc {} new TwigFunction('third', $cb);")
    repo.write("src/use.php", r"<?php use Lib\Svc;")
    repo.write("src/view.twig", "{{ third() }}")
    repo.approve("src/use.php")
    repo.approve("src/view.twig")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 0, err
    assert "depends" not in checks(rep)


@pytest.mark.parametrize("constructor,template", [("TwigFunction", "{{ same() }}"), ("TwigFilter", "{{ value|same }}")])
@pytest.mark.parametrize("other", ["src/hidden/tests/Stub.php", "src/Open.php"])
def test_twig_test_stub_does_not_hide_a_private_extension(repo, constructor, template, other):
    declaration = f"<?php new {constructor}('same', $cb);"
    repo.write("src/hidden/Extension.php", declaration)
    repo.write(other, declaration)
    if other == "src/Open.php":
        repo.approve(other)
    repo.write("src/view.twig", template)
    repo.approve("src/view.twig")
    code, rep, err = repo.audit("--max-private", "100")
    if other == "src/Open.php":
        assert code == 0, err
        assert "depends" not in checks(rep)
    else:
        assert code == 1, err
        assert checks(rep)["depends"][0]["private"] == ["src/hidden/Extension.php"]


def test_grouped_php_use_depends(repo):
    repo.write("src/hidden/C.php", r'<?php namespace A\B; class C {}')
    repo.write("src/hidden/D.php", r'<?php namespace A\B; class D {}')
    repo.write("src/use.php", r'<?php use A\B\{C, D as E};')
    repo.approve("src/use.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/C.php", "src/hidden/D.php"]


@pytest.mark.parametrize("pattern", ["*.xml", "?.xml", "[ab].xml"])
def test_xml_import_glob_depends(repo, pattern):
    repo.write("src/hidden/routes/a.xml", "<routes/>")
    repo.write("src/hidden/routes/b.xml", "<routes/>")
    repo.write("src/config/services.xml", f'<import resource="../hidden/routes/{pattern}"/>')
    repo.approve("src/config/services.xml")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/routes/a.xml", "src/hidden/routes/b.xml"]


def test_php_dependency_decision_is_blob_specific(repo):
    repo.write("src/hidden/Svc.php", r'<?php namespace App\Closed; class Svc {}')
    repo.write("src/services.xml", r'<service class="App\Closed\Svc"/>')
    repo.approve("src/services.xml")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/Svc.php"]
    repo.accepted.append(("src/services.xml", "src/hidden/Svc.php"))
    assert repo.audit("--max-private", "100")[0] == 0
    lines = (repo.root / ".github/repo-split.decisions").read_text()
    repo.write("src/services.xml", r'<service class="App\Closed\Svc"/> changed')
    repo.write(".github/repo-split.decisions", lines)
    git(repo.root, "add", "-A")
    git(repo.root, "commit", "-q", "-m", "change")
    code, rep, err = run_audit(repo.root, "--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/Svc.php"]



def test_php_class_names_are_case_insensitive(repo):
    repo.write("src/hidden/Svc.php", r'<?php namespace App\Closed; class Svc {}')
    repo.write("src/use.php", r'<?php use app\closed\svc;')
    repo.approve("src/use.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/Svc.php"]


def test_twig_function_and_filter_names_are_distinct(repo):
    repo.write("src/hidden/Filter.php", "<?php new TwigFilter('same', $cb);")
    repo.write("src/hidden/Function.php", "<?php new TwigFunction('same', $cb);")
    repo.write("src/view.twig", "{{ same(value) }}")
    repo.approve("src/view.twig")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/Function.php"]


def test_test_declarations_are_never_a_provider(repo):
    """Tests re-declare vendor classes as stubs: a declaration in a test directory is no source."""
    repo.write("src/hidden/tests/A.php", r'<?php namespace T; class Fake {}')
    repo.write("src/hidden/fixtures/B.php", r'<?php namespace T; class Fake {}')
    repo.write("src/tests/UseTest.php", r'<?php use T\Fake;')
    repo.write("src/use.php", r'<?php use T\Fake;')
    repo.approve("src/tests/UseTest.php")
    repo.approve("src/use.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 0, err
    assert "depends" not in checks(rep)


def test_open_test_stub_does_not_cover_a_private_class(repo):
    repo.write("src/hidden/Real.php", r'<?php namespace T; class Real {}')
    repo.write("tests/Stub.php", r'<?php namespace T; class Real {}')
    repo.write("src/use.php", r'<?php use T\Real;')
    repo.approve("tests/Stub.php")
    repo.approve("src/use.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/Real.php"]


@pytest.mark.parametrize("open_text", [
    "<?php namespace A\\B; // class C moved\n",
    "<?php namespace A\\B; /* class C {} */\n",
    "<?php namespace A\\B; # class C\n",
    "<?php namespace A\\B; $s = 'class C {}';\n",
    "<?php namespace A\\B; $s = <<<EOT\nclass C {}\nEOT;\n",
    "<?php namespace A\\B {} namespace { class C {} }\n",
], ids=["line-comment", "block-comment", "hash-comment", "string", "heredoc", "global-namespace"])
def test_no_fake_open_declaration_hides_a_private_class(repo, open_text):
    """Ревью #900: комментарий, строка или глобальный namespace не объявляют A\\B\\C."""
    repo.write("src/hidden/C.php", r'<?php namespace A\B; class C {}')
    repo.write("src/Open.php", open_text)
    repo.write("src/use.php", r'<?php use A\B\C;')
    repo.approve("src/Open.php")
    repo.approve("src/use.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert {f["path"]: f["private"] for f in checks(rep)["depends"]} == {"src/use.php": ["src/hidden/C.php"]}


def test_commented_twig_function_is_no_open_provider(repo):
    repo.write("src/hidden/Ext.php", "<?php new TwigFunction('same', $cb);")
    repo.write("src/Open.php", "<?php // new TwigFunction('same', $cb);\n")
    repo.write("src/view.twig", "{{ same() }}")
    repo.approve("src/Open.php")
    repo.approve("src/view.twig")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0] == {"check": "depends", "path": "src/view.twig", "private": ["src/hidden/Ext.php"]}


def test_comment_inside_grouped_use_and_uppercase_keywords(repo):
    repo.write("src/hidden/C.php", r'<?php NAMESPACE A\B; FINAL CLASS C {}')
    repo.write("src/use.php", "<?php USE A\\B\\{D, /* service */ C as E}; new E();")
    repo.approve("src/use.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert checks(rep)["depends"][0]["private"] == ["src/hidden/C.php"]


# ---- dependencies through path variables and __DIR__ (Shopware misses on PR #900) ----

def test_python_path_variable_reaches_a_private_file(repo):
    """Module-level ROOT/HARNESS pair glued to a literal reaches the private file."""
    repo.private_rules.append("tests/")
    repo.write("tests/shopware/pdp_v2_render/hw_twig.php", "<?php // stub\n")
    repo.write("src/gen.py", "\n".join([
        "from pathlib import Path",
        "ROOT = Path(__file__).resolve().parents[1]",
        "HARNESS = ROOT / 'tests/shopware/pdp_v2_render'",
        "print(f\"require {str(HARNESS / 'hw_twig.php')!r};\")",
    ]) + "\n")
    repo.approve("src/gen.py")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert {f["path"]: f["private"] for f in checks(rep)["depends"]}[
        "src/gen.py"] == ["tests/shopware/pdp_v2_render/hw_twig.php"]


@pytest.mark.parametrize("lines", [
    ["ROOT = Path(__file__).resolve().parents[1]", "PLUGINS = ROOT / 'src' / 'hidden'",
     "print(str(PLUGINS / 'conf.py'))"],
    ["BASE = os.path.dirname(__file__)", "print(os.path.join(BASE, 'hidden', 'conf.py'))"],
])
def test_python_chained_variable_and_os_path_join_reach_a_private_file(repo, lines):
    repo.write("src/gen.py", "\n".join(["from pathlib import Path", "import os.path", *lines]) + "\n")
    repo.approve("src/gen.py")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert {f["path"]: f["private"] for f in checks(rep)["depends"]}[
        "src/gen.py"] == ["src/hidden/conf.py"]


@pytest.mark.parametrize("statement", [
    "require_once __DIR__ . '/autoload_twig.php';",
    "require_once __DIR__ . '/../parts/autoload_twig.php';",
    "include dirname(__DIR__) . '/parts/autoload_twig.php';",
    "require_once dirname(__FILE__) . '/autoload_twig.php';",
    "include_once dirname(__DIR__, 2) . '/a/parts/autoload_twig.php';",
    "require 'autoload_twig.php';",
    "require_once('autoload_twig.php');",
], ids=["dir", "dir-parent", "dirname-dir", "dirname-file", "dirname-levels", "bare", "bare-call"])
def test_php_dir_relative_require_depends(repo, statement):
    repo.write(".github/repo-split.conf", CONF + "EXCLUDE=src/a/parts/autoload_twig.php\n")
    repo.private_rules.append("src/a/parts/autoload_twig.php")
    repo.write("src/a/parts/autoload_twig.php", "<?php // stub\n")
    repo.write("src/a/parts/page.php", "<?php\n" + statement + "\n")
    repo.approve("src/a/parts/page.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert {f["path"]: f["private"] for f in checks(rep)["depends"]}[
        "src/a/parts/page.php"] == ["src/a/parts/autoload_twig.php"]


def test_php_dirname_chain_and_parent_dir_require_depend(repo):
    """dirname(__DIR__, 3) and __DIR__ . '/../...' reach a private file outside the own tree."""
    repo.write(".github/repo-split.conf",
               CONF + "EXCLUDE=src/shopware/custom\nEXCLUDE=src/wave4_render/product_definition_stub.php\n")
    repo.private_rules += ["src/shopware/custom/plugins/X/config.xml", "src/wave4_render/product_definition_stub.php"]
    repo.write("src/shopware/custom/plugins/X/config.xml", "<config/>\n")
    repo.write("src/wave4_render/product_definition_stub.php", "<?php // stub\n")
    repo.write("src/a/b/c/page.php",
               "<?php\nrequire_once dirname(__DIR__, 3) . '/shopware/custom/plugins/X/config.xml';\n")
    repo.approve("src/a/b/c/page.php")
    repo.write("src/pdp/page.php",
               "<?php\nrequire_once __DIR__ . '/../wave4_render/product_definition_stub.php';\n")
    repo.approve("src/pdp/page.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert {f["path"]: f["private"] for f in checks(rep)["depends"]} == {
        "src/a/b/c/page.php": ["src/shopware/custom/plugins/X/config.xml"],
        "src/pdp/page.php": ["src/wave4_render/product_definition_stub.php"],
    }


def test_open_unknown_and_out_of_root_targets_do_not_depend(repo):
    repo.write("src/parts/open_helper.php", "<?php\n")
    repo.approve("src/parts/open_helper.php")
    repo.private_rules.append("outside.php")
    repo.write("outside.php", "<?php\n")
    repo.write("src/gen.py", "print(UNKNOWN / 'hidden' / 'conf.py')\n")  # UNKNOWN is no path: no guess
    repo.approve("src/gen.py")
    repo.write("src/parts/page.php", "<?php\n" + "\n".join([
        "require_once __DIR__ . '/open_helper.php';",
        "require_once $dynamic . '/autoload_twig.php';",
        "require_once sprintf('%s/x.php', __DIR__);",
        "require_once __DIR__ . '/../../../../outside.php';",
    ]) + "\n")
    repo.approve("src/parts/page.php")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 0, (err, rep)
    assert "depends" not in checks(rep)


def _paths_mod():
    import importlib.util
    spec = importlib.util.spec_from_file_location("audit_paths_mod", AUDIT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_py_path_refs_resolves_variables_and_skips_unknowns():
    mod = _paths_mod()
    files = {"tests/shopware/pdp_v2_render/hw_twig.php", "src/hidden/conf.py", "src/other.py"}
    text = "\n".join([
        "from pathlib import Path",
        "import os.path",
        "ROOT = Path(__file__).resolve().parents[1]",
        "HARNESS = ROOT / 'tests/shopware/pdp_v2_render'",
        "BASE = os.path.dirname(__file__)",
        "print(str(HARNESS / 'hw_twig.php'))",
        "print(os.path.join(BASE, 'hidden', 'conf.py'))",
        "print(str(HIDE / 'hw_twig.php'))",  # never assigned at module level
        "ROOT = UNKNOWN / 'other'",  # an unknown value adds nothing, the known one stays
        "print(str(ROOT / 'src' / 'other.py'))",
        "print(str(UNKNOWN / 'src' / 'hidden' / 'hw_twig.php'))",
    ])
    assert mod.py_path_refs(text, "src/gen.py", files) == {
        "tests/shopware/pdp_v2_render/hw_twig.php", "src/hidden/conf.py", "src/other.py"}


@pytest.mark.parametrize("code, want", [
    ("require_once __DIR__ . '/twig.php';", "src/parts/twig.php"),
    ("require dirname(__FILE__) . '/twig.php';", "src/parts/twig.php"),
    ("include_once dirname(__DIR__) . '/twig.php';", "src/twig.php"),
    ("require_once('twig.php');", "src/parts/twig.php"),
    ("require __DIR__.'/../parts/twig.php';", "src/parts/twig.php"),
    ("include __DIR__ . '/twig.php' ?>\n<b>", "src/parts/twig.php"),
    ("$c = f(require __DIR__ . '/twig.php', 1);", "src/parts/twig.php"),
    ("return (require __DIR__ . '/twig.php')['key'];", "src/parts/twig.php"),
    ("if (!include 'twig.php') { die; }", "src/parts/twig.php"),
    ("$c = (include 'twig.php') ?: [];", "src/parts/twig.php"),
    ("$html = (include __DIR__ . '/twig.php') . $body;", "src/parts/twig.php"),
    ("$html = (include('twig.php')) . $body;", "src/parts/twig.php"),
    ("require \\dirname(__DIR__) . '/twig.php';", "src/twig.php"),
    ("require dirname(dirname(__FILE__)) . DIRECTORY_SEPARATOR . 'twig.php';", "src/twig.php"),
    ("require realpath(__DIR__ . '/../twig.php');", "src/twig.php"),
    ("require (__DIR__ . '/') . 'twig.php';", "src/parts/twig.php"),
    ("require '../' . 'twig.php';", "src/twig.php"),
    ("if ($show):include __DIR__ . '/twig.php'; endif;", "src/parts/twig.php"),
    ("$c = ['a'=>include 'twig.php'];", "src/parts/twig.php"),
    ("Loader::include('twig.php');", None),
    ("echo \"require __DIR__ . '/twig.php';\";", None),
    ("$x->include('twig.php'); $require = 'twig.php';", None),
    ("require dirname(__DIR__, 0) . '/twig.php';", None),
    ("require " + "(" * 5000 + "'twig.php'" + ")" * 5000 + ";", None),
    ("// require_once __DIR__ . '/twig.php';", None),
    ("require_once $dynamic . '/twig.php';", None),
    ("require __DIR__ . '/twig.php' . $suffix;", None),
    ("require ('twig.php') . $suffix;", None),
    ("require_once sprintf('%s/twig.php', __DIR__);", None),
    ("require_once __DIR__ . '/../../../outside.php';", None),
    ('require_once __DIR__ . "/interpolated_$v/twig.php";', None),
])
def test_php_require_refs_resolves_dir_and_literals(code, want):
    files = {"src/parts/twig.php", "src/twig.php", "outside.php"}
    refs = _paths_mod().php_require_refs(f"<?php\n{code}\n", "src/parts/page.php", files)
    assert refs == ({want} if want else set())


# ---- PHP path variables and constants (issue #1103): a name means every value given to it
# anywhere in the same file, the rule the Python side of this module already follows ----

@pytest.mark.parametrize("code, want", [
    ("$p = __DIR__;\nrequire $p . '/twig.php';", {"src/parts/twig.php"}),
    ("$p = __DIR__ . '/twig.php';\nrequire $p;", {"src/parts/twig.php"}),
    ("$p = '/twig.php';\nrequire __DIR__ . $p;", {"src/parts/twig.php"}),
    ("$p = __DIR__;\n$file = '/twig.php';\nrequire $p . $file;", {"src/parts/twig.php"}),
    ("$p = $q;\n$q = __DIR__;\nrequire $p . '/twig.php';", {"src/parts/twig.php"}),
    ("$p = __DIR__;\nrequire dirname($p) . '/twig.php';", {"src/twig.php"}),
    ("$p = __DIR__ . '/twig.php';\nif ($x) {\n    $p = __DIR__ . '/other.php';\n}\nrequire $p;",
     {"src/parts/twig.php", "src/parts/other.php"}),
    ("function f($p = __DIR__) { return $p; }\nrequire f($p) . '/twig.php';", set()),
    ("$q = __DIR__;\nfunction f($p = $q) { return $p; }\nrequire $q . '/twig.php';", {"src/parts/twig.php"}),
    ("const P = __DIR__;\nrequire P . '/twig.php';", {"src/parts/twig.php"}),
    ("const P = __DIR__ . '/twig.php';\nrequire P;", {"src/parts/twig.php"}),
    ("const P = __DIR__;\nrequire \\P . '/twig.php';", {"src/parts/twig.php"}),
    ("define('P', __DIR__);\nrequire P . '/twig.php';", {"src/parts/twig.php"}),
    ("define('P', __DIR__ . '/twig.php');\nrequire P;", {"src/parts/twig.php"}),
    ("define(\"P\", __DIR__);\nrequire P . '/twig.php';", {"src/parts/twig.php"}),
    ("const P = __DIR__;\nconst Q = '/twig.php';\nrequire P . Q;", {"src/parts/twig.php"}),
    ("class C { const T = __DIR__; }\nrequire C::tpl() . '/twig.php';", set()),  # a static method call
    ("class C { const T = __DIR__; }\nrequire C::$t . '/twig.php';", set()),  # a static property
    ("class C { const T = __DIR__; }\nrequire Other::T . '/twig.php';", set()),  # a class of another file
    ("$p = foreign();\nrequire $p . '/twig.php';", set()),
    ("$p = __DIR__ . $suffix;\nrequire $p . '/twig.php';", set()),
    ("$x .= '/twig.php';\nrequire $x;", set()),  # the left of .= is unknown: the value is too
    ("$p = __DIR__;\n$p .= $unknown . '/twig.php';\nrequire $p;", set()),
    ("$p = __DIR__;\nrequire $p->dir . '/twig.php';", set()),
    ("$p = __DIR__;\nrequire $p['k'] . '/twig.php';", set()),
    ("define('P' . $s, '/x');\nrequire P . '/twig.php';", set()),  # a dynamic name defines nothing
    ("require P . '/twig.php';", set()),  # a constant of another file
])
def test_php_require_refs_follows_same_file_variables_and_constants(code, want):
    files = {"src/parts/twig.php", "src/twig.php", "src/parts/other.php"}
    refs = _paths_mod().php_require_refs(f"<?php\n{code}\n", "src/parts/page.php", files)
    assert refs == want


def test_php_dot_assign_extends_the_known_value():
    mod = _paths_mod()
    code = "<?php\n$p = __DIR__ . '/parts';\n$p .= '/twig.php';\nrequire $p;\n"
    assert mod.php_require_refs(code, "src/page.php", {"src/parts/twig.php"}) == {"src/parts/twig.php"}


def test_php_self_reference_extends_a_value_once_per_line():
    """$p = $p . '/a' на строке расширяет каждое значение один раз: повторных суффиксов
    (.bak.bak от одной строки) нет, и расширения не вытесняют настоящие значения из потолка."""
    mod = _paths_mod()
    code = "<?php\n$name = 'twig.php';\n$name .= '.bak';\n$name = $name . '.old';\nrequire __DIR__ . '/' . $name;\n"
    files = {"src/twig.php", "src/twig.php.bak", "src/twig.php.old", "src/twig.php.bak.old",
             "src/twig.php.bak.bak", "src/twig.php.old.old"}
    assert mod.php_require_refs(code, "src/gen.php", files) == {
        "src/twig.php", "src/twig.php.bak", "src/twig.php.old", "src/twig.php.bak.old"}


def test_php_variable_cycle_is_bounded_and_keeps_the_real_path():
    mod = _paths_mod()
    seeded = "<?php\n$a = __DIR__;\n$b = $a . '/1';\n$a = $b . '/2';\nrequire $a . '/twig.php';\n"
    files = {"src/twig.php", "src/1/2/twig.php"}
    assert mod.php_require_refs(seeded, "src/gen.php", files) >= files
    empty = "<?php\n$a = $b . '/1';\n$b = $a . '/2';\nrequire $a . '/twig.php';\n"
    assert mod.php_require_refs(empty, "src/gen.php", files) == set()


def test_php_variable_with_more_values_than_the_limit_keeps_the_real_ones():
    mod = _paths_mod()
    flood = "".join(f"$p = __DIR__ . '/j{i}';\n" for i in range(80))
    code = "<?php\n$p = __DIR__ . '/twig.php';\n" + flood + "require $p;\n"
    assert mod.php_require_refs(code, "src/gen.php", {"src/twig.php"}) == {"src/twig.php"}


@pytest.mark.parametrize("junk", [
    "// $p = '/comment/twig.php';\n$evil = '/comment';\n",
    "/* $p = __DIR__ . '/comment'; $q = '/x'; */\n",
    "echo '$p = /string/twig.php';\n",
    "$s = <<<'EOT'\n$p = '/heredoc/twig.php';\nEOT;\n",
    "?> <b>$p = '/html/twig.php';</b> <?php\n",
])
def test_php_assignments_outside_code_do_not_count(junk):
    """Присваивания в комментариях, строках, heredoc и HTML вне PHP-тегов не считаются."""
    text = "<?php\n" + junk + "$p = __DIR__;\nrequire $p . '/twig.php';\n"
    assert _paths_mod().php_require_refs(text, "src/parts/page.php", {"src/parts/twig.php"}) == {
        "src/parts/twig.php"}


def test_php_path_variable_growth_stays_bounded():
    """Цепочка $p = $p . '/a' растёт на строку; после потолка длины и числа значений каждая
    строка — константа, экспоненциального роста значения и времени нет (зеркало Python)."""
    import time
    mod = _paths_mod()
    start = time.process_time()
    code = "<?php\n$p = __DIR__;\n" + "$p = $p . '/a';\n" * 20_000
    assert mod.php_require_refs(code, "src/gen.php", set()) == set()
    assert time.process_time() - start < 2.0


def test_php_path_variable_values_travel_a_long_chain_in_linear_time():
    """$x0 = $x1, $x1 = $x2 ... с известным значением в конце — в обоих порядках строк."""
    mod = _paths_mod()

    def chain(k: int, backwards: bool) -> str:
        lines = [f"$x{i} = $x{i + 1};" for i in range(k)] + [f"$x{k} = __DIR__;"]
        return "<?php\n" + "\n".join(lines[::-1] if backwards else lines) + "\nrequire $x0 . '/twig.php';\n"

    files = {"src/twig.php"}
    for backwards in (False, True):
        assert mod.php_require_refs(chain(2_000, backwards), "src/gen.php", files) == files
    ratio = _growth(lambda t: mod.php_require_refs(t, "src/gen.php", set()),
                    lambda n: chain(n, False), 250)
    assert ratio < 24, f"php: 8x longer chain took {ratio:.1f}x time, expected < 24 (linear ~8)"


def test_many_php_dot_assignments_take_linear_time():
    mod = _paths_mod()
    ratio = _growth(lambda t: mod.php_require_refs(t, "src/run.php", set()),
                    lambda k: "<?php\n$x = __DIR__ . '/a';\n" + "$x .= $extra;\n" * k, 2_000)
    assert ratio < 24, f"php: 8x input took {ratio:.1f}x time, expected < 24 (linear ~8)"


@pytest.mark.parametrize("code", [
    "p = Path(__file__).parent\np /= 'hidden'\np /= 'conf.json'\np.read_text()",
    "a = b = Path(__file__).parent / 'hidden'\nopen(b / 'conf.json')",
    "if (p := Path(__file__).parent / 'hidden').is_dir():\n    open(p / 'conf.json')",
    "p: Path = Path(__file__).parent / 'hidden'\nopen(p / 'conf.json')",
    "open((base := Path(__file__).parent) / 'hidden' / 'conf.json')",
    "base = Path('settings.ini').parent\nopen(f'{base}/src/hidden/conf.json')",
    "open((Path(__file__).parent / 'hidden' / '..').absolute().parent / 'conf.json')",
    "import pathlib\nopen(pathlib.Path(__file__).parent / 'hidden/conf.json')",
    "open(Path(__file__).with_name('hidden') / 'conf.json')",
    "open(str(Path(__file__).parent) + '/hidden/' + 'conf.json')",
    "d = Path(__file__).absolute().parent\nopen(f'{d}/hidden/{\"conf\"}.json')",
    "from os.path import dirname, join\nopen(join(dirname(__file__), 'hidden', 'conf.json'))",
    "from os import path\nopen(path.join(path.dirname(__file__), 'hidden', 'conf.json'))",
    "d = Path('/srv') if x else Path(__file__).parent\nopen(d / 'hidden' / 'conf.json')",
])
def test_every_way_to_assign_a_path_is_followed(code):
    text = f"from pathlib import Path\n{code}\n"
    assert _paths_mod().py_path_refs(text, "src/run.py", {"src/hidden/conf.json"}) == {"src/hidden/conf.json"}


def test_php_dot_path_is_taken_from_both_usual_working_directories():
    """`./x` и `../x` PHP берёт от рабочей папки: у веб-сервера это папка скрипта, у команды — корень репо."""
    refs = _paths_mod().php_require_refs
    files = {"src/config.php", "config.php", "src/bin/config.php"}
    assert refs("<?php require realpath('./') . '/config.php';", "src/bin/run.php", files) == {
        "src/bin/config.php", "config.php"}
    assert refs("<?php require './config.php';", "src/bin/run.php", files) == {"src/bin/config.php", "config.php"}
    assert refs("<?php require '../config.php';", "src/bin/run.php", files) == {"src/config.php"}
    # a bare name is looked up in include_path: "." (the working directory), then the script's folder
    assert refs("<?php require 'config.php';", "src/bin/run.php", files) == {"src/bin/config.php", "config.php"}
    assert refs("<?php require 'src' . DIRECTORY_SEPARATOR . 'config.php';", "src/bin/run.php", files) == {
        "src/config.php"}
    # realpath() is absolute before anything around it is applied
    assert refs("<?php require dirname(realpath('.')) . '/config.php';", "src/bin/run.php", files) == {"src/config.php"}
    assert refs("<?php require dirname(realpath('../..')) . '/config.php';", "src/bin/run.php", files) == set()


@pytest.mark.parametrize("code, value", [  # the values PHP 8 itself gives
    ("dirname('.')", "."), ("dirname('..')", "."), ("dirname('./')", "."), ("dirname('a', 3)", "."),
    ("dirname('')", ""), ("dirname('/')", "/"), ("dirname('//')", "/"), ("dirname('/a')", "/"),
    ("dirname('../lib/')", ".."), ("dirname('a//b')", "a"), ("dirname('//a')", "/"),
])
def test_php_dirname_of_a_relative_path_is_the_one_php_gives(code, value):
    mod = _paths_mod()
    assert mod._php_path(code, 0, "/r/src/run.php", "/r/src", 0)[0] == value


def test_php_path_with_a_doubled_leading_slash_is_the_same_file():
    refs = _paths_mod().php_require_refs
    assert refs("<?php require '/' . __DIR__ . '/config.php';", "src/run.php", {"src/config.php"}) == {"src/config.php"}


@pytest.mark.parametrize("page", [
    "<td>#<?php require __DIR__ . '/x.php'; ?></td>",
    "<p>it's // <?= 1 ?> /* <?php require __DIR__ . '/x.php' ?></p>",
    "<?php // note ?> <b>\"</b> <?php require __DIR__ . '/x.php';",
    "<?php $a = '?>'; # end\nrequire __DIR__ . '/x.php';",
    "<?xml version='1.0'?>\n#<? require __DIR__ . '/x.php' ?>",
    "<?php $t = <<<'EOT'\n?> # '\nEOT;\nrequire __DIR__ . '/x.php';",
])
def test_html_around_php_is_not_code(page):
    assert _paths_mod().php_require_refs(page, "src/page.php", {"src/x.php"}) == {"src/x.php"}


@pytest.mark.parametrize("page", [
    "<?php $a = 1; ?> require __DIR__ . '/x.php';", "<?php // require __DIR__ . '/x.php';\n",
    "<?php /* ?> <?php require __DIR__ . '/x.php'; */",
])
def test_text_that_php_does_not_run_is_not_a_require(page):
    assert _paths_mod().php_require_refs(page, "src/page.php", {"src/x.php"}) == set()


def test_php_lexer_time_is_linear_on_many_tags():
    for part in ("<b>#<?php a(); ?>", "?>", "<?php //", "?> <"):
        ratio = _growth(lambda t: _paths_mod().php_code(t, keep_strings=True), lambda n: "<?php " + part * n, 2_000)
        assert ratio < 24, (part, ratio)


def _growth(fn, make, n: int) -> float:
    """How many times longer fn takes on an 8x larger input (best of three runs each).
    A ratio, not a wall-clock budget: a busy CI runner slows both sizes alike, so the
    check does not depend on machine speed. Linear work gives about 8, quadratic about 64."""
    import time

    def best(text):
        runs = []
        for _ in range(3):
            start = time.perf_counter()
            fn(text)
            runs.append(time.perf_counter() - start)
        return min(runs)
    small, large = make(n), make(8 * n)
    best(small)  # warm-up
    return best(large) / max(best(small), 1e-6)


def test_path_variable_search_is_bounded_on_long_chains():
    mod = _paths_mod()
    py = lambda k: "ROOT = Path(__file__).resolve().parents[1]\n" + "x = ROOT / 'a'\n" * k
    php = lambda k: "<?php\n" + "require_once __DIR__ . '/a.php';\n" * k
    assert mod.py_path_refs(py(16_000), "src/gen.py", set()) == set()
    assert mod.php_require_refs(php(16_000), "src/gen.php", set()) == set()
    py_ratio = _growth(lambda t: mod.py_path_refs(t, "src/gen.py", set()), py, 2_000)
    php_ratio = _growth(lambda t: mod.php_require_refs(t, "src/gen.php", set()), php, 2_000)
    assert py_ratio < 24, f"py_path_refs: 8x input took {py_ratio:.1f}x time, expected < 24 (linear ~8)"
    assert php_ratio < 24, f"php_require_refs: 8x input took {php_ratio:.1f}x time, expected < 24 (linear ~8)"


def test_a_name_glued_to_a_path_variable_is_followed():
    text = "import os\np = os.path.join(os.path.dirname(__file__), 'config')\np += '.json'\nopen(p)\n"
    assert _paths_mod().py_path_refs(text, "src/run.py", {"src/config.json"}) == {"src/config.json"}


def test_a_suffix_added_to_a_name_does_not_crowd_out_the_real_paths():
    head = "from pathlib import Path\nbase = Path(__file__).parent / ('prod' if prod else 'dev')\nname = 'config.json'\n"
    files = {f"src/{d}/config.json{s}" for d in ("prod", "dev") for s in ("", ".bak", ".old", ".bak.old", ".bak.bak")}
    refs = _paths_mod().py_path_refs
    once = {f"src/{d}/config.json{s}" for d in ("prod", "dev") for s in ("", ".bak")}
    assert refs(head + "if backup:\n    name += '.bak'\nopen(base / name)\n", "src/run.py", files) == once
    # two of them, in the order written, also when the value comes from a variable assigned below
    two = "if backup:\n    name += '.bak'\nif old:\n    name = name + '.old'\nopen(base / name)\n"
    late = head.replace("'config.json'", "default") + two + "default = 'config.json'\n"
    for text in (head + two, late):
        assert refs(text, "src/run.py", files) == files - {f"src/{d}/config.json.bak.bak" for d in ("prod", "dev")}
    many = "".join(f"if a{i}:\n    name += '.x{i}'\n" for i in range(9))
    assert refs(head + many + "open(base / name)\n", "src/run.py", files) >= {
        "src/prod/config.json", "src/dev/config.json"}


@pytest.mark.parametrize("default", [
    "base = None\nbase = base or Path(__file__).parent", "base = base or Path(__file__).parent",
    "base = None\nbase = Path(__file__).parent if base is None else base",
    "def f(base=None):\n    base = base or Path(__file__).parent\n    open(base / 'hidden' / 'conf.json')",
])
def test_a_default_for_an_unknown_variable_is_followed(default):
    use = "" if "open(" in default else "open(base / 'hidden' / 'conf.json')\n"
    text = f"from pathlib import Path\n{default}\n{use}"
    assert _paths_mod().py_path_refs(text, "src/run.py", {"src/hidden/conf.json"}) == {"src/hidden/conf.json"}


def test_many_additions_to_one_unknown_variable_take_linear_time():
    mod = _paths_mod()
    ratio = _growth(lambda t: mod.py_path_refs(t, "src/run.py", set()), lambda k: "x = ''\n" + "x += extra\n" * k, 2_000)
    assert ratio < 24, f"8x input took {ratio:.1f}x time, expected < 24 (linear ~8)"


def test_a_page_without_php_tags_has_no_php_code():
    page = "<pre>require __DIR__ . '/x.php';</pre>"
    assert _paths_mod().php_require_refs(page, "src/page.php", {"src/x.php"}) == set()


def test_an_empty_path_is_the_dot_pathlib_gives():
    text = "from pathlib import Path\nb = Path('')\nf = 'cfg'\nopen(f'{b}/{f}/private.json')\n"
    assert _paths_mod().py_path_refs(text, "src/run.py", {"cfg/private.json"}) == {"cfg/private.json"}


@pytest.mark.parametrize("backwards", [False, True])
def test_path_variable_values_travel_a_long_chain_in_linear_time(backwards):
    """x0 = x1, x1 = x2 ... with the known value at the end, in both orders."""
    mod = _paths_mod()

    def chain(k):
        lines = [f"x{i} = x{i + 1}" for i in range(k)] + [f"x{k} = Path(__file__).parent"]
        return "\n".join(lines[::-1] if backwards else lines) + "\nopen(x0 / 'priv.json')\n"
    assert mod.py_path_refs(chain(2_000), "t/gen.py", {"t/priv.json"}) == {"t/priv.json"}
    ratio = _growth(lambda t: mod.py_path_refs(t, "t/gen.py", set()), chain, 1_000)
    assert ratio < 24, f"8x longer chain took {ratio:.1f}x time, expected < 24 (linear ~8)"


def test_growth_check_flags_quadratic_work():
    """Negative control for _growth: quadratic work must exceed the bound the test above uses."""
    def quadratic(text):
        lines = text.splitlines()
        return sum(1 for i in range(len(lines)) for _ in range(i))
    assert _growth(quadratic, lambda k: "a\n" * k, 500) > 24


# ---- path variables, round 2 (PR #928 review): reassignment, functions, joinpath,
# os.path wrappers, broken files, dirname levels, parents above the root ----

def _sample_files():
    return {"t/x/priv.php", "t/priv.json", "cfg/p.yaml"}


def test_reassigned_path_variable_follows_the_new_value():
    """Переприсваивание R = R / 'x' внутри составной инструкции не теряется (на уровне модуля
    оно и раньше шло). parents[1] от t/deep/test_a.py — это каталог t/; от t/test_a.py был бы
    корень репо (семантика pathlib, её и держим)."""
    mod = _paths_mod()
    text = "\n".join([
        "from pathlib import Path",
        "import os",
        "R = Path(__file__).resolve().parents[1]",
        "if os.environ.get('HW_SPLIT'):",
        "    R = R / 'x'",
        "print(open(R / 'priv.php'))",
    ]) + "\n"
    assert mod.py_path_refs(text, "t/deep/test_a.py", _sample_files()) == {"t/x/priv.php"}
    flat = "\n".join([  # control: the same reassignment at module level was already followed
        "from pathlib import Path",
        "R = Path(__file__).resolve().parents[1]",
        "R = R / 'x'",
        "print(open(R / 'priv.php'))",
    ]) + "\n"
    assert mod.py_path_refs(flat, "t/deep/test_a.py", _sample_files()) == {"t/x/priv.php"}


def test_a_variable_stands_for_every_value_assigned_to_it():
    """Порядок присваиваний не угадывается: какое значение увидит использование, зависит от запуска.
    Потерянная зависимость хуже лишней, которую разберёт человек."""
    mod = _paths_mod()
    head = "from pathlib import Path\nR = Path(__file__).parent\n"
    use = "(R / 'x' / 'priv.php').read_text()\n"
    for later in ("R = None\n", "R = Path('other')\n"):
        assert mod.py_path_refs(head + use + later, "t/test_a.py", _sample_files()) == {"t/x/priv.php"}, later
    # a function defined between two assignments runs after both
    text = head + "def f():\n    return open(R / 'priv.php')\nR = R / 'x'\nf()\n"
    assert mod.py_path_refs(text, "t/test_a.py", _sample_files()) == {"t/x/priv.php"}


@pytest.mark.parametrize("root", [
    "os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))",
    "(Path(__file__).parent / '..').resolve()",
])
def test_repo_root_reached_through_dots(root):
    mod = _paths_mod()
    text = f"import os\nfrom pathlib import Path\nR = {root}\nopen(os.path.join(R, 'cfg', 'p.yaml'))\n"
    assert mod.py_path_refs(text, "t/test.py", _sample_files()) == {"cfg/p.yaml"}


@pytest.mark.parametrize("expr, want", [
    ("os.path.join(os.path.dirname(__file__), '', 'priv.json')", "t/priv.json"),
    ("Path(__file__).parent / '' / 'priv.json'", "t/priv.json"),
    ("(Path(__file__).parent / 'x/').parents[2] / 't' / 'priv.json'", None),  # above the root
    ("(Path(__file__).parent / 'x/').parents[0] / 't' / 'priv.json'", "t/t/priv.json"),
    ("Path(__file__).parent.joinpath('x//').parent / 'priv.json'", "t/priv.json"),
    ("(Path(__file__).parent / './x/.').parent / 'priv.json'", "t/priv.json"),
    ("os.path.join(os.path.dirname(os.path.join(os.path.dirname(__file__), 'x/')), 'priv.json')", "t/x/priv.json"),
])
def test_slashes_and_empty_parts_follow_python(expr, want):
    """Пустая часть не теряет путь; pathlib убирает завершающий слеш, os.path.dirname — нет (ревью #928)."""
    private = {"t/priv.json", "t/t/priv.json", "t/x/priv.json", "priv.json"}
    refs = _paths_mod().py_path_refs(f"open({expr})\n", "t/main.py", private)
    assert refs - {"priv.json"} == ({want} if want else set())


@pytest.mark.parametrize("root, want", [
    ('Path("..").resolve().parent', set()), ('Path("..").resolve()', set()),  # above the repo
    ("Path().resolve()", {"cfg/secret.json"}), ("Path()", {"cfg/secret.json"}),
    ("Path.cwd()", set()),  # a test may have moved to a temporary directory
    ('Path("t").resolve().parent', {"cfg/secret.json"}), ('Path(os.path.abspath(""))', {"cfg/secret.json"}),
])
def test_a_relative_path_is_resolved_from_the_repo_root(root, want):
    text = f"import os\nfrom pathlib import Path\nROOT = {root}\nopen(ROOT / 'cfg' / 'secret.json')\n"
    assert _paths_mod().py_path_refs(text, "t/a.py", {"cfg/secret.json"}) == want


@pytest.mark.parametrize("root", [
    "os.path.normpath('.')", "os.path.normpath('')", "Path(__file__).resolve(strict=True).parents[1]",
    "Path(__file__).resolve(True).parents[1]", "Path(os.path.realpath(__file__, strict=True)).parents[1]",
])
def test_common_spellings_of_the_repo_root(root):
    text = f"import os\nfrom pathlib import Path\nROOT = {root}\nopen(os.path.join(ROOT, 'cfg', 'p.json'))\n"
    assert _paths_mod().py_path_refs(text, "src/main.py", {"cfg/p.json"}) == {"cfg/p.json"}


def test_dirname_of_a_bare_name_is_an_empty_part():
    text = ("import os\nname = 'conf.py'\nfolder = os.path.dirname(name)\n"
            "open(os.path.join(os.path.dirname(__file__), folder, name))\n")
    assert _paths_mod().py_path_refs(text, "t/a.py", {"t/conf.py"}) == {"t/conf.py"}


@pytest.mark.parametrize("n", [3, 40])
def test_assignments_in_reverse_order_are_all_followed(n):
    """Значения разрешаются до конца, сколько бы присваиваний ни шло в обратном порядке (ревью #928)."""
    lines = [f"v{i} = v{i + 1} / 'd{i}'" for i in range(n)] + [f"v{n} = Path(__file__).parent"]
    want = "t/" + "/".join(f"d{i}" for i in reversed(range(n))) + "/secret.json"
    text = "from pathlib import Path\n" + "\n".join(lines) + "\nopen(v0 / 'secret.json')\n"
    assert _paths_mod().py_path_refs(text, "t/test.py", {want}) == {want}


@pytest.mark.parametrize("expr, want", [
    ("dirname(__DIR__) . '//' . 'cfg' . '/secret.php'", {"cfg/secret.php"}),
    ("dirname(__DIR__) . '_shared' . '/secret.php'", set()),  # PHP glues: a neighbour of the repo
    ("dirname(__DIR__) . 'cfg/secret.php'", set()),
    ("__DIR__ . '/../cfg//./secret.php'", {"cfg/secret.php"}),
    ("dirname(__FILE__, 2) . '/cfg/secret.php'", {"cfg/secret.php"}),
    ("dirname(__FILE__) . '/x.php'", {"t/x.php"}),
    ("dirname(__DIR__, 2) . '/cfg/secret.php'", set()),
    ("'x.php'", {"t/x.php"}),
])
def test_php_path_is_glued_the_way_php_does(expr, want):
    private = {"cfg/secret.php", "_shared/secret.php", "t/x.php"}
    assert _paths_mod().php_require_refs(f"<?php\nrequire {expr};\n", "t/main.php", private) == want


@pytest.mark.parametrize("deep", ["1/" * 600 + "1", "a" + ".b" * 600 + "()", "Path('p')" + " / 'd'" * 600])
def test_a_deep_expression_hides_nothing_else(deep):
    text = f"from pathlib import Path\nopen(Path(__file__).parent / 'priv.json')\nx = {deep}\n"
    assert _paths_mod().py_path_refs(text, "t/main.py", {"t/priv.json"}) == {"t/priv.json"}


def test_above_the_root_through_resolve_does_not_invent_a_path():
    mod = _paths_mod()
    text = ("from pathlib import Path\nR = (Path(__file__).parent / '..').resolve().parents[0]\n"
            "open(R / 't' / 'x' / 'priv.php')\n")
    assert mod.py_path_refs(text, "t/test.py", _sample_files()) == set()


def test_unmatched_php_require_is_scanned_in_linear_time():
    mod = _paths_mod()
    ratio = _growth(lambda t: mod.php_require_refs(t, "a.php", set()),
                    lambda n: "<?php\nrequire" + " " * n + "$var;\n", 20_000)
    assert ratio < 24, ratio


def test_function_body_above_the_assignment_gets_the_final_value():
    mod = _paths_mod()
    text = ("from pathlib import Path\ndef f():\n    return open(R / 'priv.php')\n"
            "R = Path(__file__).parent / 'x'\n")
    assert mod.py_path_refs(text, "t/test_a.py", _sample_files()) == {"t/x/priv.php"}


def test_assignment_inside_a_function_reaches_a_private_file():
    mod = _paths_mod()
    text = "\n".join([
        "from pathlib import Path",
        "def f():",
        "    H = Path(__file__).parent / 'x'",
        "    return H / 'priv.php'",
        "print(f())",
    ]) + "\n"
    assert mod.py_path_refs(text, "t/test_a.py", _sample_files()) == {"t/x/priv.php"}


def test_joinpath_reaches_a_private_file():
    mod = _paths_mod()
    text = "\n".join([
        "from pathlib import Path",
        "H = Path(__file__).parent",
        "print(H.joinpath('x', 'priv.php'))",
    ]) + "\n"
    assert mod.py_path_refs(text, "t/test_a.py", _sample_files()) == {"t/x/priv.php"}


@pytest.mark.parametrize("wrapper", ["abspath", "realpath", "normpath"])
def test_os_path_wrapper_inside_dirname_reaches_a_private_file(wrapper):
    mod = _paths_mod()
    text = "\n".join([
        "import os.path",
        f"D = os.path.dirname(os.path.{wrapper}(__file__))",
        "print(os.path.join(D, 'priv.json'))",
    ]) + "\n"
    assert mod.py_path_refs(text, "t/test_a.py", _sample_files()) == {"t/priv.json"}


def test_broken_python_file_still_yields_its_path_refs():
    """Файл с SyntaxError не даёт пустой ответ: построчный откат разбирает уцелевшие строки."""
    mod = _paths_mod()
    text = "\n".join([
        "from pathlib import Path",
        "H = Path(__file__).parent",
        "print(H / 'priv.json')",
        "this line is ( not python",
    ]) + "\n"
    assert mod.py_path_refs(text, "t/test_a.py", _sample_files()) == {"t/priv.json"}


def test_audit_reports_path_dependency_in_a_broken_python_file(repo):
    repo.write("src/gen.py", "H = Path(__file__).parent\nprint(H / 'hidden' / 'conf.py')\n)x(\n")
    repo.approve("src/gen.py")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 1, err
    assert {f["path"]: f["private"] for f in checks(rep)["depends"]}["src/gen.py"] == ["src/hidden/conf.py"]


@pytest.mark.parametrize("expr", ["dirname(__DIR__)", "dirname(__DIR__, 1)"])
def test_php_dirname_level_one_reaches_the_repo_root(expr):
    """dirname(__DIR__) и dirname(__DIR__, 1) — одно и то же: корень репо; '/cfg/x' от корня —
    это 'cfg/x' в координатах репо, а не абсолютный путь."""
    mod = _paths_mod()
    text = f"<?php\nrequire {expr} . '/cfg/p.yaml';\n"
    assert mod.php_require_refs(text, "t/a.php", _sample_files()) == {"cfg/p.yaml"}


def test_parents_above_the_repo_root_do_not_invent_a_path():
    mod = _paths_mod()
    text = "\n".join([
        "from pathlib import Path",
        "R = Path(__file__).parents[5]",
        "print(R / 't' / 'priv.json')",
    ]) + "\n"
    assert mod.py_path_refs(text, "t/test_a.py", {"t/priv.json"}) == set()


def test_audit_does_not_depend_through_parents_above_the_root(repo):
    repo.write("src/gen.py", "from pathlib import Path\n"
               "R = Path(__file__).parents[5]\n"
               "print(R / 'src' / 'hidden' / 'conf.py')\n")
    repo.approve("src/gen.py")
    code, rep, err = repo.audit("--max-private", "100")
    assert code == 0, (err, rep)
    assert "depends" not in checks(rep)


# ---- path variables, round 3 (PR #928 re-review): bounded value growth, dirname levels,
# no in-repo path from above the repo root, indented lines in the broken-file fallback ----

def test_self_referencing_path_variable_growth_stays_bounded():
    """x = x / x удваивает значение на каждой строке: потолок длины MAX_PATH_VALUE превращает
    его в None, экспоненциального роста значения и времени нет."""
    import time
    mod = _paths_mod()
    start = time.process_time()
    for first in ("__file__", "Path('ab')"):  # relative: the join really doubles the value
        text = f"x = {first}\n" + "x = x / x\n" * 300
        assert mod.py_path_refs(text, "src/gen.py", set()) == set()
    assert time.process_time() - start < 1.0
    values = mod.py_path_values(mod._children_first(mod.ast.parse("x / x").body[0].value), "a.py",
                                {"x": frozenset({"a" * 3000})})
    assert values == frozenset()


def test_appending_path_variable_growth_stays_bounded():
    """Цепочка x = x / 'a' растёт линейно на строку, суммарно квадратично: после потолка длины
    переменная становится неизвестной и дальше каждая строка — O(1)."""
    import time
    mod = _paths_mod()
    start = time.process_time()  # its own CPU time: neighbours on the machine do not count
    assert mod.py_path_refs("x = __file__\n" + "x = x / 'a'\n" * 20_000, "src/gen.py", set()) == set()
    assert time.process_time() - start < 2.0


@pytest.mark.parametrize("expr", ["dirname(__DIR__)", "dirname(__DIR__, 0)", "dirname(__DIR__, 1)",
                                  "dirname(__DIR__, 2)"])
def test_php_dirname_of_dir_from_a_root_file_is_ignored(expr):
    """Каталог корневого a.php — сам корень репо: любой dirname(__DIR__...) уходит за корень и
    не может указывать внутрь репо (уровень 0 в PHP невалиден, уровни 1+ — выше корня)."""
    mod = _paths_mod()
    text = f"<?php\nrequire {expr} . '/cfg/p.yaml';\n"
    assert mod.php_require_refs(text, "a.php", _sample_files()) == set()


def test_php_dirname_level_above_the_directory_depth_is_ignored():
    """dirname(__DIR__, 5) из t/a.php — пять уровней вверх при глубине каталога 1: за корнем."""
    mod = _paths_mod()
    text = "<?php\nrequire dirname(__DIR__, 5) . '/cfg/p.yaml';\n"
    assert mod.php_require_refs(text, "t/a.php", _sample_files()) == set()


def test_php_dirname_huge_level_is_rejected_without_a_loop():
    """dirname(__DIR__, 10^7) и dirname(__FILE__, 10^7): уровень вне глубины файла — ссылка
    игнорируется до цикла подъёма, никакого перебора уровней."""
    import time
    mod = _paths_mod()
    start = time.monotonic()
    assert mod.php_require_refs("<?php\nrequire dirname(__DIR__, 10000000) . '/cfg/p.yaml';\n",
                                "t/a.php", _sample_files()) == set()
    assert mod.php_require_refs("<?php\nrequire dirname(__FILE__, 10000000) . '/cfg/p.yaml';\n",
                                "t/a.php", _sample_files()) == set()
    assert time.monotonic() - start < 1.0


def test_triple_os_path_dirname_above_the_root_does_not_invent_a_path():
    """Тройной os.path.dirname из t/test.py — за корнем: dirname('') — None, а не корень,
    поэтому join не собирает ложный путь t/priv.json. Двойной dirname — корень, находит."""
    mod = _paths_mod()
    text = "\n".join([
        "import os.path",
        "D = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))",
        "print(os.path.join(D, 't', 'priv.json'))",
    ]) + "\n"
    assert mod.py_path_refs(text, "t/test.py", {"t/priv.json"}) == set()
    ok = "\n".join([
        "import os.path",
        "D = os.path.dirname(os.path.dirname(__file__))",
        "print(os.path.join(D, 't', 'priv.json'))",
    ]) + "\n"
    assert mod.py_path_refs(ok, "t/test.py", {"t/priv.json"}) == {"t/priv.json"}


def test_parents_of_the_repo_root_do_not_invent_a_path():
    """parents[1] из t/test.py — корень, но parents[0] от корня — за корнем: None, путь
    t/priv.json не собирается (контроль: сам parents[1] как база — находит)."""
    mod = _paths_mod()
    text = "\n".join([
        "from pathlib import Path",
        "R = Path(__file__).resolve().parents[1].parents[0]",
        "print(R / 't' / 'priv.json')",
    ]) + "\n"
    assert mod.py_path_refs(text, "t/test.py", {"t/priv.json"}) == set()
    ok = "\n".join([
        "from pathlib import Path",
        "R = Path(__file__).resolve().parents[1]",
        "print(R / 't' / 'priv.json')",
    ]) + "\n"
    assert mod.py_path_refs(ok, "t/test.py", {"t/priv.json"}) == {"t/priv.json"}


def test_normpath_of_a_path_above_the_root_does_not_invent_a_path():
    """normpath('..') и '../t' — выше корня репо; '' и '.' — сам корень, как всякий относительный путь."""
    mod = _paths_mod()
    for base in ("os.path.normpath('..')", "os.path.normpath('../t')"):
        text = "\n".join(["import os.path", f"D = {base}", "print(os.path.join(D, 't', 'priv.json'))"]) + "\n"
        assert mod.py_path_refs(text, "t/test.py", {"t/priv.json"}) == set(), base


def test_broken_python_file_keeps_indented_lines_in_the_fallback():
    """Построчный откат парсит строку без отступа: тело функции с путём не теряется, пока
    файл в целом не разбирается из-за сломанной строки."""
    mod = _paths_mod()
    text = "\n".join([
        "from pathlib import Path",
        "def f():",
        "    H = Path(__file__).parent",
        "    print(H / 'x/priv.php')",
        "this is ( not python",
    ]) + "\n"
    assert mod.py_path_refs(text, "t/test_a.py", _sample_files()) == {"t/x/priv.php"}


@pytest.mark.parametrize("code", [
    "namespace App; const P = __DIR__; require \\App\\P . '/x.php';",
    "namespace App; const P = __DIR__; require namespace\\P . '/x.php';",
    "namespace App; define('App\\\\P', __DIR__); require P . '/x.php';",
])
def test_php_constant_forms_are_all_seen(code):
    assert _paths_mod().php_require_refs("<?php " + code, "src/a.php", {"src/x.php"}) == {"src/x.php"}


@pytest.mark.parametrize("code", [
    "$s = <<<SQL\nsome\nsql\nconst P = __DIR__;\nSQL;\nrequire P . '/x.php';",
    "const A = [1, P = __DIR__]; require P . '/x.php';",
    "const A = 'x, P = 1'; require P . '/x.php';",
])
def test_php_text_and_nested_items_are_not_constants(code):
    assert _paths_mod().php_require_refs("<?php " + code, "src/a.php", {"src/x.php"}) == set()


@pytest.mark.parametrize("code", [
    "class C { const T = __DIR__ . '/twig.php'; }\nrequire C::T;",
    "class C { public const T = __DIR__;\n    public function tpl() { return require self::T . '/twig.php'; } }",
    "class C { protected const T = __DIR__;\n    public function tpl() { return require static::T . '/twig.php'; } }",
    "class C extends B { private const T = __DIR__;\n    public function tpl() { return require parent::T . '/twig.php'; } }",
    "abstract class C { final const T = __DIR__ . '/twig.php'; }\nrequire C::T;",
    "interface I { const T = __DIR__; }\nrequire I::T . '/twig.php';",
    "enum E { const T = __DIR__; }\nrequire E::T . '/twig.php';",
    "trait Tr { const BASE = __DIR__; }\nrequire Tr::BASE . '/twig.php';",
    "class C { public const string P = __DIR__; } require C::P . '/x.php';",
    "class C { const ?string P = __DIR__; } require C::P . '/x.php';",
    "class C { const \\A\\B|string P = __DIR__; } require C::P . '/x.php';",
    "const A = 1, P = __DIR__; require P . '/x.php';",
    "const A = [1, 'a,b'], B = f(1, 2), P = __DIR__; require P . '/x.php';",
    "namespace App; use const App\\ROOT as P; const ROOT = __DIR__; require P . '/x.php';",
])
def test_php_known_gaps_are_misses_and_not_false_paths(code):
    """Пропуски, названные в описании audit.py: путь неизвестен, ложной ссылки нет."""
    private = {"src/x.php", "src/twig.php"}
    assert _paths_mod().php_require_refs("<?php " + code, "src/a.php", private) == set()


def test_php_empty_heredoc_ends_at_its_own_marker():
    code = "<?php $s = <<<TXT\nTXT;\n$p = __DIR__; require $p . '/x.php';\n$t = <<<TXT\ntext\nTXT;"
    assert _paths_mod().php_require_refs(code, "src/a.php", {"src/x.php"}) == {"src/x.php"}
