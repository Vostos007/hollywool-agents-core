"""derived_check.py: производная копия равна закрытому оригиналу без разрешённых строк.

Временные git-репо, как в соседних тестах repo-split; файлы читаются скриптом
из git на ревизии, поэтому незакоммиченное не влияет на результат.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from test_repo_split import ROOT, commit, git

TOOL = ROOT / "tools" / "repo-split" / "derived_check.py"

ORIG = (
    '<?xml version="1.0"?>\n'
    "<container>\n"
    '  <import resource="returns.xml"/>\n'
    '  <service id="main"/>\n'
    "</container>\n"
)
COPY = ORIG.replace('  <import resource="returns.xml"/>\n', "")
RULE = ('config/services.public.xml\tconfig/services.xml\t'
        '\\s*<import resource="returns\\.xml"/>\t'
        "убрать закрытый импорт returns.xml")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "closed"
    (r / "config").mkdir(parents=True)
    (r / "config" / "services.xml").write_text(ORIG)
    (r / "config" / "services.public.xml").write_text(COPY)
    (r / ".github").mkdir()
    (r / ".github" / "repo-split.derive").write_text(RULE + "\n")
    git(r, "init", "-q", "-b", "main")
    commit(r, "start")
    return r


def check(r: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(TOOL), str(r), *args],
                          capture_output=True, text=True, errors="replace")


def test_copy_minus_removed_line_matches(repo):
    r = check(repo)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert r.stderr == ""
    sha = git(repo, "rev-parse", "--verify", "HEAD").stdout.strip()
    assert f"derived {sha} rules=1 ok=1 drift=0" in r.stdout


def test_new_line_in_original_is_drift(repo):
    (repo / "config" / "services.xml").write_text(ORIG + '  <service id="extra"/>\n')
    commit(repo, "original grew, copy forgot")
    r = check(repo)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "config/services.public.xml" in r.stdout
    assert "config/services.xml:6" in r.stdout
    assert "<нет строки>" in r.stdout  # в копии строки на этом месте нет
    assert 'id="extra"' in r.stdout


def test_extra_line_in_copy_is_drift(repo):
    (repo / "config" / "services.public.xml").write_text(
        COPY.replace("</container>", '  <service id="bonus"/>\n</container>'))
    commit(repo, "copy grew alone")
    r = check(repo)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "config/services.public.xml:4" in r.stdout


def test_partial_match_is_not_removed(repo):
    """Совпадение с частью строки строку не убирает: правило должно ловить строку целиком."""
    (repo / ".github" / "repo-split.derive").write_text(
        "config/services.public.xml\tconfig/services.xml\treturns\tчастичное выражение\n")
    commit(repo, "partial rule")
    r = check(repo)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "config/services.public.xml:3" in r.stdout


@pytest.mark.parametrize("rule", [
    "config/services.public.xml\tconfig/services.xml\t\\s*<import resource=\"returns\\.xml\"/>\t",  # пустая причина
    "config/services.public.xml\tconfig/services.xml\t[\tневерное выражение",
    "../outside.xml\tconfig/services.xml\treturns\tкопия с ..",
    "config/services.public.xml\t/etc/passwd\treturns\tабсолютный оригинал",
])
def test_bad_rule_is_exit_two(repo, rule):
    (repo / ".github" / "repo-split.derive").write_text(rule + "\n")
    commit(repo, "bad rule")
    r = check(repo)
    assert r.returncode == 2, (r.stdout, r.stderr)


def test_missing_rules_file_is_exit_two(repo, tmp_path):
    r = check(repo, "--rules", str(tmp_path / "nope.derive"))
    assert r.returncode == 2, (r.stdout, r.stderr)


def test_rev_head_checks_the_commit_not_the_working_tree(repo):
    """Незакоммиченная правка копии не влияет на --rev HEAD."""
    (repo / "config" / "services.public.xml").write_text("tampered\n")
    r = check(repo, "--rev", "HEAD")
    assert r.returncode == 0, (r.stdout, r.stderr)


STUB = '  <import resource="returns-stub.xml"/>'
RULE5 = ('config/services.public.xml\tconfig/services.xml\t'
         '\\s*<import resource="returns\\.xml"/>\t' + STUB + '\t'
         "закрытые возвраты заменяет открытая заглушка")


def test_replacement_line_matches(repo):
    """Пять полей: строка оригинала заменяется строкой-заменой (returns → returns-stub)."""
    (repo / "config" / "services.public.xml").write_text(
        ORIG.replace('  <import resource="returns.xml"/>', STUB))
    (repo / ".github" / "repo-split.derive").write_text(RULE5 + "\n")
    commit(repo, "stub import")
    r = check(repo)
    assert r.returncode == 0, (r.stdout, r.stderr)


def test_replacement_rule_needs_the_replacement_in_the_copy(repo):
    """Пять полей, а в копии строки просто нет — расхождение: заглушку забыли подключить."""
    (repo / ".github" / "repo-split.derive").write_text(RULE5 + "\n")
    commit(repo, "rule wants stub, copy lacks it")
    r = check(repo)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "returns-stub.xml" in r.stdout


def test_rules_are_read_from_the_revision(repo):
    """Незакоммиченная правка правил не влияет на --rev HEAD."""
    (repo / ".github" / "repo-split.derive").write_text(
        "config/services.public.xml\tconfig/services.xml\tnothing\tослабленное правило\n")
    r = check(repo)
    assert r.returncode == 0, (r.stdout, r.stderr)
    # с закоммиченным строгим правилом та же ослабленная правка на диске не спасает дрейф
    (repo / "config" / "services.public.xml").write_text(ORIG)
    git(repo, "add", "config/services.public.xml")
    git(repo, "commit", "-q", "-m", "copy keeps the private import")
    r = check(repo)
    assert r.returncode == 1, (r.stdout, r.stderr)


def test_missing_final_newline_in_copy_is_drift(repo):
    """Codex r1 на #897: строки равны, а в копии нет завершающего перевода строки."""
    (repo / "config" / "services.public.xml").write_text(COPY.rstrip("\n"))
    commit(repo, "copy lost final newline")
    r = check(repo)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert "без перевода строки" in r.stdout


def test_rev_selects_a_historical_commit(repo):
    """Codex r1 на #897: --rev выбирает именно указанный коммит, а не HEAD."""
    good = git(repo, "rev-parse", "--verify", "HEAD").stdout.strip()
    (repo / "config" / "services.public.xml").write_text(ORIG)
    commit(repo, "copy keeps the private import")
    assert check(repo).returncode == 1
    r = check(repo, "--rev", good)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert f"derived {good} " in r.stdout


@pytest.mark.parametrize("orig,copy,ok", [
    ("keep\nremove", "keep", False),     # Codex r2 на #897: сохранённая строка потеряла LF
    ("keep\nremove", "keep\n", True),
    ("remove\nkeep\n", "keep", False),  # Codex r1 на #897
    ("a\r\nb\n", "a\nb\n", False),     # CR не теряется молча
])
def test_copy_is_compared_byte_exact(tmp_path, orig, copy, ok):
    r = tmp_path / "exact"
    r.mkdir()
    (r / "o.txt").write_bytes(orig.encode())
    (r / "c.txt").write_bytes(copy.encode())
    (r / ".github").mkdir()
    (r / ".github" / "repo-split.derive").write_text("c.txt\to.txt\tremove\tубрать строку remove\n")
    git(r, "init", "-q", "-b", "main")
    commit(r, "start")
    res = check(r)
    assert res.returncode == (0 if ok else 1), (res.stdout, res.stderr)
