"""repo-split SCHEME=snapshot: an existing repository exports a bot-made snapshot, never its history."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_repo_split import MARKER_IP, ROOT, commit, git, needs_gitleaks, run_export

BOT = "hollywool-export <export@hollywool.invalid>"
CONF = """PUBLIC_REPO=example/public
SCHEME=snapshot
PREFIX=.
INCLUDE=tools
INCLUDE=docs/open.md
EXCLUDE=tools/hh
"""


@pytest.fixture
def snap(tmp_path: Path):
    """An existing private repository (history with private files) and an empty public repo."""
    priv, pub = tmp_path / "private", tmp_path / "public.git"
    priv.mkdir()
    git(priv, "init", "-q", "-b", "main")
    (priv / "deploy").mkdir()
    (priv / "deploy" / "hosts.md").write_text("private\n")
    commit(priv, "old private history: secret plans")
    (priv / "tools" / "open").mkdir(parents=True)
    (priv / "tools" / "open" / "a.py").write_text("print('open')\n")
    (priv / "tools" / "hh").mkdir()
    (priv / "tools" / "hh" / "store.py").write_text("PRIVATE = 1\n")
    (priv / "docs").mkdir()
    (priv / "docs" / "open.md").write_text("open doc\n")
    (priv / "docs" / "private.md").write_text("private doc\n")
    (priv / ".github").mkdir()
    (priv / ".github" / "repo-split.conf").write_text(CONF)
    (priv / ".github" / "repo-split.deny").write_text(f"{MARKER_IP.replace('.', chr(92) + '.')}\ninternal-db-name\n")
    commit(priv, "second private commit")
    git(tmp_path, "init", "-q", "--bare", str(pub))
    return priv, pub


def export(priv: Path, pub: Path, *args: str, **kw) -> subprocess.CompletedProcess:
    extra = {"PUBLIC_SSH": str(pub), **kw.pop("extra_env", {})}
    return run_export(priv, pub, *args, extra_env=extra, **kw)


def pub_files(pub: Path, ref: str = "main") -> list[str]:
    return sorted(git(pub, "ls-tree", "-r", "--name-only", ref).stdout.split())


def refused(r: subprocess.CompletedProcess, text: str) -> None:
    assert r.returncode != 0, r.stderr
    assert "guards passed" not in r.stderr
    assert text in r.stderr, r.stderr


@needs_gitleaks
def test_first_snapshot_publishes_only_the_allow_list_and_no_history(snap):
    priv, pub = snap
    r = export(priv, pub, "init", "--push")
    assert r.returncode == 0, r.stderr
    assert pub_files(pub) == ["docs/open.md", "tools/open/a.py"]
    log = git(pub, "log", "--format=%an <%ae>|%cn <%ce>|%s", "main").stdout.splitlines()
    assert log == [f"{BOT}|{BOT}|Export snapshot"]
    head = git(priv, "rev-parse", "HEAD").stdout.strip()
    assert f"Private-Commit: {head}" in git(pub, "log", "-1", "--format=%B", "main").stdout
    assert "secret plans" not in git(pub, "log", "--all", "--format=%B").stdout


@needs_gitleaks
def test_next_export_is_one_commit_on_top_and_nothing_new_pushes_nothing(snap):
    priv, pub = snap
    assert export(priv, pub, "init", "--push").returncode == 0
    first = git(pub, "rev-parse", "main").stdout.strip()
    (priv / "tools" / "open" / "b.py").write_text("print('b')\n")
    (priv / "deploy" / "hosts.md").write_text("still private\n")
    commit(priv, "add b, touch deploy")
    r = export(priv, pub, "main")
    assert r.returncode == 0, r.stderr
    assert git(pub, "rev-parse", "main^").stdout.strip() == first
    assert pub_files(pub) == ["docs/open.md", "tools/open/a.py", "tools/open/b.py"]
    second = git(pub, "rev-parse", "main").stdout.strip()
    (priv / "deploy" / "hosts.md").write_text("private only\n")
    commit(priv, "private only change")
    r = export(priv, pub, "main")
    assert r.returncode == 0 and "up to date" in r.stderr, r.stderr
    assert git(pub, "rev-parse", "main").stdout.strip() == second


def test_private_marker_in_an_included_file_is_refused(snap):
    priv, pub = snap
    (priv / "tools" / "open" / "a.py").write_text(f"HOST = '{MARKER_IP}'\n")
    commit(priv, "marker")
    refused(export(priv, pub, "init", "--push", gitleaks=None), "private addresses")
    assert git(pub, "show-ref", check=False).stdout == ""


@needs_gitleaks
def test_foreign_commit_on_public_main_is_refused_not_overwritten(snap, tmp_path):
    priv, pub = snap
    assert export(priv, pub, "init", "--push").returncode == 0
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", "-b", "main", str(pub), str(work))
    (work / "docs" / "open.md").write_text("edited on public\n")
    commit(work, "direct public edit")
    git(work, "push", "-q", "origin", "main")
    foreign = git(pub, "rev-parse", "main").stdout.strip()
    (priv / "tools" / "open" / "a.py").write_text("print('new')\n")
    commit(priv, "private change")
    refused(export(priv, pub, "main"), "was not made by the export")
    assert git(pub, "rev-parse", "main").stdout.strip() == foreign


@needs_gitleaks
def test_bot_named_commit_with_another_tree_is_refused(snap, tmp_path):
    """Someone with write access forging the bot name: the tree is checked against the trailer."""
    priv, pub = snap
    assert export(priv, pub, "init", "--push").returncode == 0
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", "-b", "main", str(pub), str(work))
    (work / "docs" / "open.md").write_text("forged\n")
    src = git(priv, "rev-parse", "HEAD").stdout.strip()
    git(work, "add", "-A")
    subprocess.run(["git", "commit", "-q", "-m", "Export snapshot", "-m", f"Private-Commit: {src}"], cwd=work, check=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "hollywool-export", "GIT_AUTHOR_EMAIL": "export@hollywool.invalid",
                        "GIT_COMMITTER_NAME": "hollywool-export", "GIT_COMMITTER_EMAIL": "export@hollywool.invalid"})
    git(work, "push", "-q", "origin", "main")
    refused(export(priv, pub, "main"), "changed outside the export")


@needs_gitleaks
def test_an_older_revision_never_replaces_a_newer_export(snap):
    priv, pub = snap
    old = git(priv, "rev-parse", "HEAD").stdout.strip()
    (priv / "tools" / "open" / "a.py").write_text("print('v2')\n")
    commit(priv, "v2")
    assert export(priv, pub, "init", "--push").returncode == 0
    published = git(pub, "rev-parse", "main").stdout.strip()
    git(priv, "checkout", "-q", old)
    refused(export(priv, pub, "main"), "refusing to go back")
    assert git(pub, "rev-parse", "main").stdout.strip() == published


@needs_gitleaks
def test_adopt_accepts_a_pilot_first_commit_once(snap, tmp_path):
    priv, pub = snap
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    (work / "docs").mkdir()
    (work / "docs" / "open.md").write_text("open doc\n")
    commit(work, "pilot first export")
    git(work, "push", "-q", str(pub), "main")
    pilot = git(pub, "rev-parse", "main").stdout.strip()
    refused(export(priv, pub, "main"), "was not made by the export")
    with open(priv / ".github" / "repo-split.conf", "a") as f:
        f.write(f"ADOPT={pilot}\n")
    commit(priv, "adopt the pilot")
    r = export(priv, pub, "main")
    assert r.returncode == 0, r.stderr
    assert git(pub, "rev-parse", "main^").stdout.strip() == pilot


@needs_gitleaks
def test_preview_uses_the_trusted_conf_not_the_pr_one(snap, tmp_path):
    """A PR that adds INCLUDE=deploy to its own conf must not publish deploy/ in its preview."""
    priv, pub = snap
    assert export(priv, pub, "init", "--push").returncode == 0
    trusted = tmp_path / "trusted.conf"
    trusted.write_text(CONF)
    with open(priv / ".github" / "repo-split.conf", "a") as f:
        f.write("INCLUDE=deploy\n")
    (priv / "tools" / "open" / "c.py").write_text("print('c')\n")
    commit(priv, "pr")
    r = export(priv, pub, "preview", "7", extra_env={"REPO_SPLIT_CONF": str(trusted)})
    assert r.returncode == 0, r.stderr
    files = pub_files(pub, "preview/pr-7")
    assert "tools/open/c.py" in files and not any(f.startswith("deploy/") for f in files)
    assert git(pub, "rev-parse", "preview/pr-7^").stdout.strip() == git(pub, "rev-parse", "main").stdout.strip()


def preview_pr(snap, tmp_path, change) -> tuple[subprocess.CompletedProcess, list[str]]:
    """Publish, apply `change(priv)` as a PR and preview it with the conf of its base."""
    priv, pub = snap
    (priv / ".github" / "repo-split.decisions").write_text(
        "private\tdeploy/\thosts\nprivate\tdocs/private.md\tdoc\nprivate\tnotes/\tnotes\n")
    commit(priv, "decisions")
    assert export(priv, pub, "init", "--push").returncode == 0
    trusted = tmp_path / "trusted.conf"
    trusted.write_text(CONF)
    change(priv)
    commit(priv, "pr")
    r = export(priv, pub, "preview", "7", extra_env={"REPO_SPLIT_CONF": str(trusted)})
    return r, pub_files(pub, "preview/pr-7") if r.returncode == 0 else []


def add_line(priv: Path, *lines: str) -> None:
    with open(priv / ".github" / "repo-split.conf", "a") as f:
        f.writelines(f"INCLUDE={line}\n" for line in lines)


@needs_gitleaks
@pytest.mark.parametrize("line", ["lib/new.py", "lib/new.py:lib/new.py"])
@pytest.mark.parametrize("last_newline", [True, False])
def test_preview_holds_a_new_file_the_pr_marks_open(snap, tmp_path, last_newline, line):
    def change(priv):
        (priv / "lib").mkdir()
        (priv / "lib" / "new.py").write_text("X = 1\n")
        (priv / "tools" / "open" / "a.py").write_text("from lib.new import X\n")
        add_line(priv, line)
        if not last_newline:
            conf = priv / ".github" / "repo-split.conf"
            conf.write_text(conf.read_text().rstrip("\n"))

    r, files = preview_pr(snap, tmp_path, change)
    assert r.returncode == 0, r.stderr
    assert "lib/new.py" in files and "docs/open.md" in files


@needs_gitleaks
def test_preview_reads_a_private_rule_by_the_public_name_too(snap, tmp_path):
    """With a PREFIX the rule notes/ also closes app/notes/, whose public name is notes/."""
    priv, pub = snap
    conf = "PUBLIC_REPO=example/public\nSCHEME=snapshot\nPREFIX=app\nINCLUDE=open.md\n"
    (priv / "app" / "notes").mkdir(parents=True)
    (priv / "app" / "open.md").write_text("open app\n")
    (priv / ".github" / "repo-split.conf").write_text(conf)
    (priv / ".github" / "repo-split.decisions").write_text("private\tnotes/\tnotes\n")
    commit(priv, "app")
    assert export(priv, pub, "init", "--push").returncode == 0
    trusted = tmp_path / "trusted.conf"
    trusted.write_text(conf)
    (priv / "app" / "notes" / "new.md").write_text("new note\n")
    (priv / "app" / "lib.md").write_text("new open\n")
    add_line(priv, "notes/new.md", "lib.md")
    commit(priv, "pr")
    r = export(priv, pub, "preview", "7", extra_env={"REPO_SPLIT_CONF": str(trusted)})
    assert r.returncode == 0, r.stderr
    assert "not in this preview (private rule notes/): notes/new.md" in r.stderr
    assert pub_files(pub, "preview/pr-7") == ["lib.md", "open.md"]


@needs_gitleaks
@pytest.mark.parametrize("line,why", [
    ("docs/private.md", "the base already has it"),
    ("docs/copy.md", "a copy of a private file"),
    ("notes/new.md", "private rule notes/"),
    ("lib", "not a regular file"),
    ("lib/new.py:docs/other.md", "not a plain path"),
    ("../x", "not a plain path"),
])
def test_preview_leaves_out_what_the_base_kept_private(snap, tmp_path, line, why):
    def change(priv):
        for d in ("lib", "notes"):
            (priv / d).mkdir()
        (priv / "lib" / "new.py").write_text("X = 1\n")
        (priv / "notes" / "new.md").write_text("new note\n")
        (priv / "docs" / "copy.md").write_text((priv / "docs" / "private.md").read_text())
        (priv / ".github" / "repo-split.decisions").write_text("")
        add_line(priv, line)

    r, files = preview_pr(snap, tmp_path, change)
    assert r.returncode == 0, r.stderr
    assert f"not in this preview ({why})" in r.stderr
    assert files == ["docs/open.md", "tools/open/a.py"]


@needs_gitleaks
def test_preview_checks_a_new_open_file_like_any_other(snap, tmp_path):
    def change(priv):
        (priv / "lib").mkdir()
        (priv / "lib" / "new.py").write_text(f"HOST = '{MARKER_IP}'\n")
        add_line(priv, "lib/new.py")

    r, _ = preview_pr(snap, tmp_path, change)
    refused(r, "private addresses or keys")


@needs_gitleaks
@pytest.mark.parametrize("line_dropped", [True, False])
def test_preview_of_a_pr_that_moves_an_open_file(snap, tmp_path, line_dropped):
    def change(priv):
        (priv / "docs" / "open.md").rename(priv / "docs" / "moved.md")
        if line_dropped:
            conf = priv / ".github" / "repo-split.conf"
            conf.write_text(conf.read_text().replace("INCLUDE=docs/open.md\n", ""))
        add_line(priv, "docs/moved.md")

    r, files = preview_pr(snap, tmp_path, change)
    if line_dropped:
        assert r.returncode == 0, r.stderr
        assert files == ["docs/moved.md", "tools/open/a.py"]
    else:
        refused(r, "INCLUDE=docs/open.md matches nothing")


@needs_gitleaks
def test_preview_when_an_open_file_becomes_a_directory(snap, tmp_path):
    """The old line must not open the whole new directory."""
    def change(priv):
        doc = priv / "docs" / "open.md"
        text = doc.read_text()
        doc.unlink()
        doc.mkdir()
        (doc / "main.md").write_text(text)
        (doc / "inner.md").write_text("not listed\n")
        conf = priv / ".github" / "repo-split.conf"
        conf.write_text(conf.read_text().replace("INCLUDE=docs/open.md\n", "INCLUDE=docs/open.md/main.md\n"))

    r, files = preview_pr(snap, tmp_path, change)
    assert r.returncode == 0, r.stderr
    assert files == ["docs/open.md/main.md", "tools/open/a.py"]


@needs_gitleaks
def test_preview_when_a_directory_line_is_split_into_files(snap, tmp_path):
    def change(priv):
        (priv / "tools" / "open" / "b.py").write_text("B = 1\n")
        (priv / "tools" / "open" / "closed.py").write_text("new and not listed\n")
        conf = priv / ".github" / "repo-split.conf"
        conf.write_text(conf.read_text().replace(
            "INCLUDE=tools\n", "INCLUDE=tools/open/a.py\nINCLUDE=tools/open/b.py\n"))

    r, files = preview_pr(snap, tmp_path, change)
    assert r.returncode == 0, r.stderr
    assert files == ["docs/open.md", "tools/open/a.py", "tools/open/b.py"]


@needs_gitleaks
def test_preview_keeps_an_open_file_whose_line_alone_was_dropped(snap, tmp_path):
    """Closing a file takes effect with the merge; the preview still shows the base list."""
    def change(priv):
        conf = priv / ".github" / "repo-split.conf"
        conf.write_text(conf.read_text().replace("INCLUDE=docs/open.md\n", ""))

    r, files = preview_pr(snap, tmp_path, change)
    assert r.returncode == 0, r.stderr
    assert "docs/open.md" in files


def close_line(priv: Path, line: str, *instead: str) -> None:
    conf = priv / ".github" / "repo-split.conf"
    text = conf.read_text()
    assert f"INCLUDE={line}\n" in text
    conf.write_text(text.replace(f"INCLUDE={line}\n", "".join(f"{new}\n" for new in instead)))


@needs_gitleaks
@pytest.mark.parametrize("line, path", [("docs/open.md", "docs/open.md"), ("tools", "tools/open/a.py")])
def test_preview_hides_what_the_pr_writes_into_a_file_it_closes(snap, tmp_path, line, path):
    def change(priv):
        (priv / path).write_text("supplier margin\n")
        close_line(priv, line)

    r, files = preview_pr(snap, tmp_path, change)
    assert r.returncode == 0, r.stderr
    assert files == sorted({"docs/open.md", "tools/open/a.py"} - {path})
    assert f"not in this preview (closed and changed by the PR): {path}" in r.stderr


@needs_gitleaks
@pytest.mark.parametrize("changed", [True, False])
def test_preview_of_a_pr_that_closes_a_file_with_exclude(snap, tmp_path, changed):
    def change(priv):
        if changed:
            (priv / "tools" / "open" / "a.py").write_text("supplier margin\n")
        with open(priv / ".github" / "repo-split.conf", "a") as f:
            f.write("EXCLUDE=tools/open\n")

    r, files = preview_pr(snap, tmp_path, change)
    assert r.returncode == 0, r.stderr
    assert files == ["docs/open.md"] + ([] if changed else ["tools/open/a.py"])


@needs_gitleaks
@pytest.mark.parametrize("exclude", ["../tools", "tools/open:x", "tools/open/a.py\r", "\nEXCLUDE=tools/open"])
def test_preview_refuses_a_malformed_exclude_of_the_pr(snap, tmp_path, exclude):
    def change(priv):
        with open(priv / ".github" / "repo-split.conf", "ab") as f:
            f.write(f"EXCLUDE={exclude}\n".encode())

    r, _ = preview_pr(snap, tmp_path, change)
    refused(r, "EXCLUDE of the PR")


@needs_gitleaks
def test_preview_of_a_new_exclude_hides_new_files_whatever_their_names(snap, tmp_path):
    def change(priv):
        for name in ("my notes.md", "a[1].md", "да.md"):
            (priv / "tools" / "open" / name).write_text(f"closed {name}\n")
        (priv / "tools" / "open" / "a.py").write_text("supplier margin\n")
        with open(priv / ".github" / "repo-split.conf", "a") as f:
            f.write("EXCLUDE=tools/open\n")

    r, files = preview_pr(snap, tmp_path, change)
    assert r.returncode == 0, r.stderr
    assert files == ["docs/open.md"]


@needs_gitleaks
@pytest.mark.parametrize("line", ["INCLUDE=tools/open/a.py\0:other.py", "EXCLUDE=tools/op\0en", "# \0"])
def test_preview_refuses_a_list_of_the_pr_with_a_nul_byte(snap, tmp_path, line):
    def change(priv):
        (priv / "tools" / "open" / "a.py").write_text("supplier margin\n")
        close_line(priv, "tools", line)

    r, _ = preview_pr(snap, tmp_path, change)
    refused(r, "must not contain NUL bytes")


@needs_gitleaks
@pytest.mark.parametrize("instead, shown", [
    (["INCLUDE=tools/open/a.py"], True),  # still open under a narrower line: an ordinary edit
    (["INCLUDE=tools/open"], True),
    (["INCLUDE=tools/open/a.py:other.py"], False),  # opens another public name, not this one
])
def test_preview_of_an_edited_file_whose_line_is_replaced(snap, tmp_path, instead, shown):
    def change(priv):
        (priv / "tools" / "open" / "a.py").write_text("A = 2\n")
        close_line(priv, "tools", *instead)

    r, files = preview_pr(snap, tmp_path, change)
    assert r.returncode == 0, r.stderr
    assert ("tools/open/a.py" in files) is shown


@needs_gitleaks
def test_prefix_is_cut_from_public_paths(snap):
    priv, pub = snap
    (priv / "redesign" / "panel" / "tests").mkdir(parents=True)
    (priv / "redesign" / "panel" / "tests" / "t.py").write_text("x = 1\n")
    (priv / "redesign" / "other.md").write_text("private\n")
    (priv / ".github" / "repo-split.conf").write_text(
        "PUBLIC_REPO=example/public\nSCHEME=snapshot\nPREFIX=redesign\nINCLUDE=panel\n")
    commit(priv, "redesign")
    assert export(priv, pub, "init", "--push").returncode == 0
    assert pub_files(pub) == ["panel/tests/t.py"]


@pytest.mark.parametrize("line, text", [
    ("INCLUDE=../deploy", "must be a relative path"),
    ("INCLUDE=tools/./hh", "must be a relative path"),
    ("INCLUDE=/etc", "must be a relative path"),
    ("INCLUDE=nothing-here", "matches nothing"),
])
def test_bad_include_is_refused(snap, line, text):
    priv, pub = snap
    (priv / ".github" / "repo-split.conf").write_text(CONF + line + "\n")
    commit(priv, "bad include")
    refused(export(priv, pub, "init", gitleaks=None), text)


def test_snapshot_needs_an_include(snap):
    priv, pub = snap
    (priv / ".github" / "repo-split.conf").write_text("PUBLIC_REPO=example/public\nSCHEME=snapshot\nPREFIX=.\n")
    commit(priv, "no include")
    refused(export(priv, pub, "init", gitleaks=None), "needs at least one INCLUDE")


def test_symbolic_link_in_an_include_is_refused(snap):
    priv, pub = snap
    (priv / "tools" / "open" / "link").symlink_to("/etc/hostname")
    commit(priv, "link")
    refused(export(priv, pub, "init", gitleaks=None), "symbolic link or submodule")


@needs_gitleaks
def test_private_marker_in_a_later_export_is_refused(snap):
    priv, pub = snap
    assert export(priv, pub, "init", "--push").returncode == 0
    first = git(pub, "rev-parse", "main").stdout.strip()
    (priv / "docs" / "open.md").write_text("db: internal-db-name\n")
    commit(priv, "marker later")
    refused(export(priv, pub, "main"), "private addresses")
    assert git(pub, "rev-parse", "main").stdout.strip() == first


def test_guard_lets_a_snapshot_pr_change_both_sides(snap):
    from test_repo_split import guard
    priv, pub = snap
    base = git(priv, "rev-parse", "HEAD").stdout.strip()
    (priv / "tools" / "open" / "a.py").write_text("print('x')\n")
    (priv / "deploy" / "hosts.md").write_text("changed\n")
    commit(priv, "both sides")
    r = guard(priv, base, "HEAD")
    assert r.returncode == 0 and "public=true" in r.stdout, r.stderr


@pytest.mark.parametrize("prefix", ["..", "a/../b", "./a"])
def test_prefix_with_dot_parts_is_refused(snap, prefix):
    priv, pub = snap
    (priv / ".github" / "repo-split.conf").write_text(CONF.replace("PREFIX=.", f"PREFIX={prefix}"))
    commit(priv, "bad prefix")
    refused(export(priv, pub, "init", gitleaks=None), "must not contain . or .. parts")


@needs_gitleaks
def test_exclude_holds_when_a_root_file_of_the_same_name_differs(snap):
    """PREFIX=app, EXCLUDE=tools/private.txt, and a different tools/private.txt at the root."""
    priv, pub = snap
    (priv / "app" / "tools").mkdir(parents=True)
    (priv / "app" / "tools" / "ok.py").write_text("x = 1\n")
    (priv / "app" / "tools" / "private.txt").write_text("private plan\n")
    (priv / "tools" / "private.txt").write_text("another file\n")
    (priv / ".github" / "repo-split.conf").write_text(
        "PUBLIC_REPO=example/public\nSCHEME=snapshot\nPREFIX=app\nINCLUDE=tools\nEXCLUDE=tools/private.txt\n")
    commit(priv, "app")
    r = export(priv, pub, "init", "--push")
    assert r.returncode == 0, r.stderr
    assert pub_files(pub) == ["tools/ok.py"]


def test_init_stops_when_the_public_repository_cannot_be_listed(snap, tmp_path):
    priv, _ = snap
    missing = tmp_path / "missing.git"
    r = export(priv, missing, "init", gitleaks=None)
    assert r.returncode != 0 and "cannot list the public repository" in r.stderr, r.stderr


@needs_gitleaks
def test_preview_refuses_lists_that_changed_on_main_since_the_pr_base(snap, tmp_path):
    """A re-run of an old PR workflow after main changed its allow list is refused."""
    priv, pub = snap
    assert export(priv, pub, "init", "--push").returncode == 0
    (priv / "tools" / "open" / "c.py").write_text("print('c')\n")
    commit(priv, "pr")
    newer = tmp_path / "newer.conf"
    newer.write_text(CONF + "INCLUDE=deploy\n")
    r = export(priv, pub, "preview", "8", extra_env={"REPO_SPLIT_CONF": str(newer)})
    refused(r, "is not the one of this PR's base")
    assert git(pub, "show-ref", "preview/pr-8", check=False).stdout == ""


@needs_gitleaks
def test_adopt_makes_a_bot_commit_even_for_the_same_tree(snap, tmp_path):
    priv, pub = snap
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    (work / "tools" / "open").mkdir(parents=True)
    (work / "tools" / "open" / "a.py").write_text("print('open')\n")
    (work / "docs").mkdir()
    (work / "docs" / "open.md").write_text("open doc\n")
    commit(work, "pilot")
    git(work, "push", "-q", str(pub), "main")
    pilot = git(pub, "rev-parse", "main").stdout.strip()
    with open(priv / ".github" / "repo-split.conf", "a") as f:
        f.write(f"ADOPT={pilot}\n")
    commit(priv, "adopt")
    r = export(priv, pub, "main")
    assert r.returncode == 0, r.stderr
    assert git(pub, "rev-parse", "main^").stdout.strip() == pilot
    assert git(pub, "log", "-1", "--format=%an", "main").stdout.strip() == "hollywool-export"


@needs_gitleaks
def test_include_maps_a_private_path_to_another_public_path(snap):
    """Public-only files (the public workflow) live under another private name."""
    priv, pub = snap
    (priv / "public" / "workflows").mkdir(parents=True)
    (priv / "public" / "workflows" / "preview.yml").write_text("name: preview\n")
    (priv / "public" / "README.md").write_text("open readme\n")
    (priv / ".github" / "repo-split.conf").write_text(
        CONF + "INCLUDE=public/workflows:.github/workflows\nINCLUDE=public/README.md:README.md\n")
    commit(priv, "public scaffolding")
    assert export(priv, pub, "init", "--push").returncode == 0
    assert pub_files(pub) == [".github/workflows/preview.yml", "README.md", "docs/open.md", "tools/open/a.py"]


def test_two_includes_on_one_public_path_are_refused(snap):
    priv, pub = snap
    (priv / ".github" / "repo-split.conf").write_text(CONF + "INCLUDE=docs/private.md:docs/open.md\n")
    commit(priv, "clash")
    refused(export(priv, pub, "init", gitleaks=None), "same public path")


@pytest.mark.parametrize("line, text", [
    ("INCLUDE=tools:../x", "must be a relative path"),
    ("INCLUDE=../x:tools", "must be a relative path"),
    ("INCLUDE=tools:", "must be a relative path"),
    ("EXCLUDE=a:b", "takes one public path"),
])
def test_bad_mapping_is_refused(snap, line, text):
    priv, pub = snap
    (priv / ".github" / "repo-split.conf").write_text(CONF + line + "\n")
    commit(priv, "bad map")
    refused(export(priv, pub, "init", gitleaks=None), text)


@pytest.mark.parametrize("deny, include, private", [
    ("DENY_PATHS_EXTRA=^docs/private/\n", "INCLUDE=docs:manual\n", "docs/private/clients.txt"),
    ("", "INCLUDE=inventory:configs\n", "inventory/hosts.txt"),
])
def test_mapping_keeps_the_forbidden_private_path_check(snap, deny, include, private):
    priv, pub = snap
    (priv / private).parent.mkdir(parents=True, exist_ok=True)
    (priv / private).write_text("plain text\n")
    (priv / ".github" / "repo-split.conf").write_text(CONF + deny + include)
    commit(priv, "mapped private dir")
    refused(export(priv, pub, "init", gitleaks=None), "forbidden private paths would become public")


def test_names_with_a_tab_are_not_false_duplicates(snap):
    priv, pub = snap
    (priv / "tools" / "open" / "a\tb").write_text("1\n")
    (priv / "tools" / "open" / "a\tc").write_text("2\n")
    commit(priv, "tabs")
    r = export(priv, pub, "init", gitleaks=None)
    assert "same public path" not in r.stderr, r.stderr


# ---------- snapshot_test.sh: the open tests of the unpacked snapshot ----------

SCRIPT = ROOT / "tools" / "repo-split" / "snapshot_test.sh"
SUMMARY = re.compile(
    r"^snapshot (?P<tree>[0-9a-f]{40}) files=(?P<files>\d+) test_files=(?P<test_files>\d+) "
    r"collected=(?P<collected>\d+) passed=(?P<passed>\d+) failed=(?P<failed>\d+) "
    r"errors=(?P<errors>\d+) skipped=(?P<skipped>\d+) missing=(?P<missing>\d+)$")


def snaptest(priv: Path, *args: str, extra_env=None) -> subprocess.CompletedProcess:
    # PYTHONPATH is passed through on purpose: the script must survive a caller who sets it
    # (the closed-checkout leak test relies on the script's own unset, not on this helper).
    env = {**os.environ, **(extra_env or {})}
    for k in ("REPO_SPLIT_CONF", "REPO_SPLIT_DENY"):
        env.pop(k, None)
    return subprocess.run([str(SCRIPT), str(priv), *args], cwd=priv, capture_output=True,
                          text=True, errors="replace", env=env, timeout=900)


def summary(r: subprocess.CompletedProcess) -> dict[str, str]:
    lines = [l for l in r.stdout.splitlines() if l.startswith("snapshot ")]
    assert len(lines) == 1, r.stdout
    m = SUMMARY.match(lines[0])
    assert m, lines[0]
    return m.groupdict()


def test_list_writes_the_published_tree(snap, tmp_path):
    priv, pub = snap
    d = tmp_path / "list"
    d.mkdir()
    r = run_export(priv, pub, "list", "HEAD", str(d), gitleaks=None)
    assert r.returncode == 0, r.stderr
    tree = (d / "tree").read_text().strip()
    assert re.fullmatch(r"[0-9a-f]{40}", tree), tree
    assert sorted(git(priv, "ls-tree", "-r", "--name-only", tree).stdout.split()) \
        == ["docs/open.md", "tools/open/a.py"]


def test_snapshot_test_green(snap):
    priv, pub = snap
    (priv / "tools" / "open" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    commit(priv, "green test")
    r = snaptest(priv, "HEAD")
    assert r.returncode == 0, r.stdout + r.stderr
    s = summary(r)
    assert s["files"] == "3" and s["test_files"] == "1" and s["collected"] == "1"
    assert s["passed"] == "1" and s["failed"] == "0" and s["errors"] == "0"
    assert s["skipped"] == "0" and s["missing"] == "0"


@pytest.mark.parametrize("flags", [["-q"], ["-v"], ["-qq"], ["-vx"], ["-vk", "ok"]])
def test_snapshot_test_green_with_user_output_flag(snap, flags):
    """A caller's output flag after -- must not change what the collection reports:
    -q/-v switch the --collect-only output format and used to read as collected=0."""
    priv, pub = snap
    (priv / "tools" / "open" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    commit(priv, "green test")
    base = summary(snaptest(priv, "HEAD"))
    r = snaptest(priv, "HEAD", "--", *flags)
    assert r.returncode == 0, r.stdout + r.stderr
    assert summary(r)["collected"] == base["collected"] == "1"


def test_snapshot_test_reports_a_failing_open_test(snap):
    priv, pub = snap
    (priv / "tools" / "open" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    (priv / "tools" / "open" / "test_bad.py").write_text("def test_bad():\n    assert False\n")
    commit(priv, "failing test")
    r = snaptest(priv, "HEAD")
    assert r.returncode == 1, r.stdout + r.stderr
    s = summary(r)
    assert s["failed"] == "1" and s["passed"] == "1"
    assert s["errors"] == "0" and s["missing"] == "0"


def test_snapshot_test_closed_import_fails_collection(snap):
    """PYTHONPATH to the repo in the caller's env must not leak the closed checkout into the run."""
    priv, pub = snap
    (priv / "tools" / "open" / "test_leak.py").write_text("import tools.hh.store\n\ndef test_leak():\n    assert True\n")
    commit(priv, "leak probe")
    r = snaptest(priv, "HEAD", extra_env={"PYTHONPATH": str(priv)})
    assert r.returncode == 1, r.stdout + r.stderr
    s = summary(r)
    assert s["missing"] == "1" and s["test_files"] == "1"


def test_snapshot_test_ignores_pytest_env_from_the_caller(snap):
    """PYTEST_* in the caller's env must not change the run: --setup-only collects but executes nothing."""
    priv, pub = snap
    (priv / "tools" / "open" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    commit(priv, "green test")
    r = snaptest(priv, "HEAD", extra_env={"PYTEST_ADDOPTS": "--setup-only"})
    assert r.returncode == 0, r.stdout + r.stderr
    s = summary(r)
    assert s["test_files"] == "1" and s["collected"] == "1"
    assert s["passed"] == "1" and s["failed"] == "0" and s["errors"] == "0"


def test_snapshot_test_runs_a_test_the_tree_ships_even_if_export_ignore_hides_it(snap):
    """The expected tests come from the published tree, not from what `git archive` unpacks:
    export-ignore in the tree's .gitattributes must not silently drop a shipped test."""
    priv, pub = snap
    (priv / ".github" / "repo-split.conf").write_text(CONF + "INCLUDE=.gitattributes\n")
    (priv / ".gitattributes").write_text("tools/open/test_bad.py export-ignore\n")
    (priv / "tools" / "open" / "test_bad.py").write_text("def test_bad():\n    assert False\n")
    commit(priv, "export-ignored failing test")
    r = snaptest(priv, "HEAD")
    assert r.returncode == 1, r.stdout + r.stderr
    s = summary(r)
    assert s["test_files"] == "1" and s["collected"] == "1" and s["failed"] == "1"


def test_snapshot_test_does_not_run_excluded_files(snap):
    priv, pub = snap
    (priv / "tools" / "open" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    # EXCLUDE=tools/hh removes this file from the snapshot: its failure must never run.
    (priv / "tools" / "hh" / "test_hidden.py").write_text("def test_hidden():\n    assert False\n")
    commit(priv, "excluded test")
    r = snaptest(priv, "HEAD")
    assert r.returncode == 0, r.stdout + r.stderr
    s = summary(r)
    assert s["test_files"] == "1" and s["passed"] == "1" and s["failed"] == "0"


SKIP_TEST_PY = "import pytest\n\n@pytest.mark.skip(reason='not now')\n\ndef test_skip():\n    assert True\n"


def test_snapshot_test_skipped_test_fails(snap):
    """A skipped test never ran: the run must fail and name the skipped test."""
    priv, pub = snap
    (priv / "tools" / "open" / "test_skip.py").write_text(SKIP_TEST_PY)
    commit(priv, "skipped test")
    r = snaptest(priv, "HEAD")
    assert r.returncode == 1, r.stdout + r.stderr
    s = summary(r)
    assert s["passed"] == "0" and s["skipped"] == "1" and s["failed"] == "0" and s["missing"] == "0"
    assert "test_skip" in r.stderr, r.stderr


def test_snapshot_test_max_skipped_allows_the_allowed_number(snap):
    priv, pub = snap
    (priv / "tools" / "open" / "test_skip.py").write_text(SKIP_TEST_PY)
    commit(priv, "skipped test")
    r = snaptest(priv, "HEAD", "--max-skipped", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert summary(r)["skipped"] == "1"


def test_snapshot_test_max_skipped_leading_zero_is_decimal(snap):
    """--max-skipped 08 means 8 (printf %d used to die on the octal-looking 08):
    nine skips must still exceed it, and the skipped tests must be named."""
    priv, pub = snap
    body = "".join(f"@pytest.mark.skip(reason='not now')\ndef test_skip{i}():\n    assert True\n\n\n" for i in range(9))
    (priv / "tools" / "open" / "test_skip.py").write_text("import pytest\n\n\n" + body)
    commit(priv, "nine skips")
    r = snaptest(priv, "HEAD", "--max-skipped", "08")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "invalid octal" not in r.stderr, r.stderr
    assert "exceed --max-skipped 8" in r.stderr, r.stderr
    assert "test_skip0" in r.stderr, r.stderr


@pytest.mark.parametrize("value", ["-1", "x"])
def test_snapshot_test_bad_max_skipped_is_a_usage_error(snap, value):
    priv, pub = snap
    r = snaptest(priv, "HEAD", "--max-skipped", value)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--max-skipped" in r.stderr, r.stderr


def test_snapshot_test_runs_on_a_bare_repository(snap, tmp_path):
    """A bare mirror has no work tree: the unpacking must still work (checkout-index needs one)."""
    priv, pub = snap
    (priv / "tools" / "open" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    commit(priv, "green test")
    bare = tmp_path / "mirror.git"
    git(tmp_path, "clone", "-q", "--bare", str(priv), str(bare))
    env = {**os.environ, "REPO_SPLIT_CONF": str(priv / ".github" / "repo-split.conf"),
           "REPO_SPLIT_DENY": str(priv / ".github" / "repo-split.deny")}
    r = subprocess.run([str(SCRIPT), str(bare), "HEAD"], cwd=bare, capture_output=True,
                       text=True, errors="replace", env=env, timeout=900)
    assert r.returncode == 0, r.stdout + r.stderr
    s = summary(r)
    assert s["test_files"] == "1" and s["passed"] == "1" and s["missing"] == "0"


def test_snapshot_test_fails_when_only_the_collection_pass_fails(snap):
    """Codex r4 на 80b896ea: сбор вернул ошибку после записи списка, прогон зелёный —
    итог не должен быть успехом."""
    priv, pub = snap
    (priv / "tools" / "open" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    (priv / "tools" / "open" / "conftest.py").write_text(
        "def pytest_sessionfinish(session, exitstatus):\n"
        "    if session.config.option.collectonly:\n"
        "        session.exitstatus = 3\n")
    commit(priv, "collection pass fails")
    r = snaptest(priv, "HEAD")
    assert r.returncode == 1, r.stdout + r.stderr
    assert summary(r)["collected"] == "1" and summary(r)["passed"] == "1"


@needs_gitleaks
def test_previous_export_is_verified_with_its_own_list(snap):
    priv, pub = snap
    assert export(priv, pub, "init", "--push").returncode == 0
    config = priv / ".github/repo-split.conf"
    config.write_text(CONF + "INCLUDE=docs/private.md\n")
    commit(priv, "approve another example")
    result = export(priv, pub, "main")
    assert result.returncode == 0, result.stderr
    assert pub_files(pub) == ["docs/open.md", "docs/private.md", "tools/open/a.py"]
    config.write_text(CONF)
    commit(priv, "withdraw the example")
    result = export(priv, pub, "main")
    assert result.returncode == 0, result.stderr
    assert pub_files(pub) == ["docs/open.md", "tools/open/a.py"]


@needs_gitleaks
def test_previous_export_rejects_repository_switch(snap):
    priv, pub = snap
    assert export(priv, pub, "init", "--push").returncode == 0
    before = git(pub, "rev-parse", "main").stdout
    (priv / ".github/repo-split.conf").write_text(CONF.replace("example/public", "example/other"))
    commit(priv, "different destination")
    refused(export(priv, pub, "main"), "previous snapshot repository or prefix mismatch")
    assert git(pub, "rev-parse", "main").stdout == before


def _mapped_pr(snap, tmp_path, base_line, change):
    priv, pub = snap
    conf = CONF + f"INCLUDE={base_line}\n"
    (priv / "src").mkdir()
    (priv / "src" / "a.py").write_text("A = 1\n")
    (priv / ".github" / "repo-split.conf").write_text(conf)
    commit(priv, "mapped")
    assert export(priv, pub, "init", "--push").returncode == 0
    trusted = tmp_path / "trusted.conf"
    trusted.write_text(conf)
    change(priv)
    commit(priv, "pr")
    r = export(priv, pub, "preview", "7", extra_env={"REPO_SPLIT_CONF": str(trusted)})
    return r, pub_files(pub, "preview/pr-7") if r.returncode == 0 else []


@needs_gitleaks
@pytest.mark.parametrize("clash", [False, True])
def test_preview_new_file_beside_a_mapped_directory(snap, tmp_path, clash):
    """src:lib is open; lib/new.py is another file, a clash only when src/new.py exists too."""
    def change(priv):
        (priv / "lib").mkdir()
        (priv / "lib" / "new.py").write_text("X = 1\n")
        if clash:
            (priv / "src" / "new.py").write_text("X = 2\n")
        add_line(priv, "lib/new.py")

    r, files = _mapped_pr(snap, tmp_path, "src:lib", change)
    if clash:
        refused(r, "two INCLUDEs give the same public path")
    else:
        assert r.returncode == 0, r.stderr
        assert {"lib/a.py", "lib/new.py"} <= set(files)


@needs_gitleaks
def test_preview_line_rewritten_as_a_mapping_to_itself_is_the_same_line(snap, tmp_path):
    def change(priv):
        conf = priv / ".github" / "repo-split.conf"
        conf.write_text(conf.read_text().replace("INCLUDE=src\n", "INCLUDE=src:src\n"))
        (priv / "src" / "new.py").write_text("X = 1\n")

    r, files = _mapped_pr(snap, tmp_path, "src", change)
    assert r.returncode == 0, r.stderr
    assert {"src/a.py", "src/new.py"} <= set(files)


@needs_gitleaks
@pytest.mark.parametrize("how", ["move", "copy", "paste"])
def test_preview_leaves_out_private_content_under_an_open_name(snap, tmp_path, how):
    """A kept line covers the name, but the content was private in the base."""
    def change(priv):
        doc, a = priv / "docs" / "private.md", priv / "tools" / "open" / "a.py"
        (a if how == "paste" else a.with_name("moved.md")).write_text(doc.read_text())
        a.with_name("empty.py").write_text("")
        if how == "move":
            doc.unlink()

    r, files = preview_pr(snap, tmp_path, change)
    assert r.returncode == 0, r.stderr
    name = "tools/open/a.py" if how == "paste" else "tools/open/moved.md"
    assert f"a copy of a private file): {name}" in r.stderr and name not in files
    assert "tools/open/empty.py" in files


@needs_gitleaks
def test_preview_trusts_the_base_not_a_lagging_public_main(snap, tmp_path):
    """Public main still shows the text; the base has already closed it."""
    priv, pub = snap
    (priv / "old.md").write_text((priv / "docs" / "private.md").read_text())
    (priv / ".github" / "repo-split.conf").write_text(CONF + "INCLUDE=old.md\n")
    commit(priv, "open")
    assert export(priv, pub, "init", "--push").returncode == 0
    (priv / "old.md").unlink()
    (priv / ".github" / "repo-split.conf").write_text(CONF)
    commit(priv, "closed")
    trusted = tmp_path / "trusted.conf"
    trusted.write_text(CONF)
    (priv / "docs" / "private.md").rename(priv / "new.md")
    add_line(priv, "new.md")
    commit(priv, "pr")
    r = export(priv, pub, "preview", "7", extra_env={"REPO_SPLIT_CONF": str(trusted)})
    assert r.returncode == 0, r.stderr
    assert "a copy of a private file): new.md" in r.stderr
    assert "new.md" not in pub_files(pub, "preview/pr-7")


@needs_gitleaks
@pytest.mark.parametrize("order", [1, -1])
def test_a_public_file_inside_another_public_file_is_refused(snap, order):
    priv, pub = snap
    lines = ["INCLUDE=docs/open.md:out/doc/child.md\n", "INCLUDE=tools/open/a.py:out/doc\n"][::order]
    (priv / ".github" / "repo-split.conf").write_text(CONF.split("INCLUDE=")[0] + "".join(lines))
    commit(priv, "clash")
    refused(export(priv, pub, "init"), "one INCLUDE gives a file where another gives a directory")


@needs_gitleaks
def test_preview_stops_when_git_cannot_hash(snap, tmp_path):
    priv, pub = snap
    assert export(priv, pub, "init", "--push").returncode == 0
    commit(priv, "pr")
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "git").write_text(f'#!/bin/sh\n[ "$1" != hash-object ] || exit 128\nexec {shutil.which("git")} "$@"\n')
    (fake / "git").chmod(0o755)
    trusted = tmp_path / "trusted.conf"
    trusted.write_text(CONF)
    r = export(priv, pub, "preview", "7", extra_env={"REPO_SPLIT_CONF": str(trusted),
                                                    "PATH": f"{fake}:{os.environ['PATH']}"})
    assert r.returncode == 128, r.stderr
