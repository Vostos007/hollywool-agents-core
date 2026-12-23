"""Проверка установки и состава быстрого pre-push."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

ROOT = Path(__file__).resolve().parents[2]


def repo_with_installer(tmp_path):
    repo = tmp_path / "repo"
    (repo / "install").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name in ("git_pre_push.sh", "register_pre_push.py", "manifest_io.py"):
        shutil.copy2(ROOT / "install" / name, repo / "install" / name)
    return repo


def install(repo, *args):
    return subprocess.run(["python3", str(repo / "install/register_pre_push.py"), *args],
                          capture_output=True, text=True)


def test_install_idempotent_and_restore(tmp_path):
    repo = repo_with_installer(tmp_path)
    hook = repo / ".git/hooks/pre-push"
    assert install(repo).returncode == 0
    assert hook.is_file() and not hook.is_symlink()
    assert install(repo).returncode == 0
    assert "hollywool" in hook.read_text()
    assert install(repo, "--restore").returncode == 0
    assert not hook.exists()
    assert install(repo, "--restore").returncode == 0


def test_custom_hooks_path_refuses_install_and_restore(tmp_path):
    repo = repo_with_installer(tmp_path)
    hook = repo / ".git/hooks/pre-push"
    assert install(repo).returncode == 0
    original = hook.read_bytes()
    custom = repo / "custom-hooks"
    custom.mkdir()
    subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", str(custom)], check=True)
    for args in ((), ("--restore",)):
        result = install(repo, *args)
        assert result.returncode != 0 and "hooksPath" in result.stdout
    assert not (custom / "pre-push").exists()
    assert hook.read_bytes() == original


def test_export_ignored_bad_file_is_checked(tmp_path):
    repo = repo_with_installer(tmp_path)
    checks = repo / ".github/checks"
    checks.mkdir(parents=True)
    for name in ("compiles", "composite_limits", "no_secrets", "no_absolute_paths",
                 "skill_length", "manifest_sha"):
        (checks / f"{name}.py").write_text(
            "import pathlib\nfor p in pathlib.Path('.').glob('*.py'): compile(p.read_text(), str(p), 'exec')\n"
        )
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / ".gitattributes").write_text("bad.py export-ignore\n")
    (repo / "bad.py").write_text("def broken(:\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "bad"], check=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                         capture_output=True, text=True).stdout.strip()
    result = subprocess.run(["sh", str(repo / "install/git_pre_push.sh")], cwd=repo,
                            input=f"refs/heads/test {sha} refs/heads/test {'0' * 40}\n",
                            capture_output=True, text=True)
    assert result.returncode != 0 and "compiles.py" in result.stderr


def test_snapshot_uses_raw_git_blobs(tmp_path):
    for variant in ("autocrlf", "eol", "missing-filter", "smudge", "mode"):
        case = tmp_path / variant
        repo = repo_with_installer(case)

        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args], check=True,
                                  capture_output=True, text=True)

        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "Test")
        attrs = {"eol": "data.txt text eol=crlf\n",
                 "missing-filter": "data.txt filter=absent text eol=crlf\n",
                 "smudge": "data.txt filter=hide\n"}.get(variant, "")
        (repo / ".gitattributes").write_text(attrs)
        data = b"bad\n" if variant == "smudge" else b"first\nsecond\n"
        (repo / "data.txt").write_bytes(data)
        if variant == "smudge":
            git("config", "filter.hide.smudge", "printf 'first\\nsecond\\n'")
        if variant == "mode":
            (repo / "data.txt").chmod(0o755)
            (repo / "link").symlink_to("data.txt")
        checks = repo / ".github/checks"
        checks.mkdir(parents=True)
        check = "from pathlib import Path\np = Path('data.txt')\nassert p.read_bytes() == b'first\\nsecond\\n'\n"
        if variant == "mode":
            check += "assert p.stat().st_mode & 0o111\nassert Path('link').is_symlink()\nassert Path('link').readlink() == Path('data.txt')\n"
        for name in ("compiles", "composite_limits", "no_secrets", "no_absolute_paths",
                     "skill_length"):
            (checks / f"{name}.py").write_text(check)
        shutil.copy2(ROOT / ".github/checks/manifest_sha.py", checks / "manifest_sha.py")
        digest = hashlib.sha256(b"first\nsecond\n").hexdigest()
        (repo / "manifest.yaml").write_text(f"- name: data\n  path: data.txt\n  sha256: {digest}\n")
        # фиксгейт-репо закрытый (нет PUBLIC_SNAPSHOT): правило признака требует
        # manifest.private.yaml с записями, иначе manifest_sha.py отклонит push
        (repo / "manifest.private.yaml").write_text(
            f"- name: data-private\n  path: data.txt\n  sha256: {digest}\n")
        git("add", ".")
        git("commit", "-qm", "fixture")
        if variant == "autocrlf":
            git("config", "core.autocrlf", "true")
        sha = git("rev-parse", "HEAD").stdout.strip()
        result = subprocess.run(["sh", str(repo / "install/git_pre_push.sh")], cwd=repo,
                                input=f"refs/heads/test {sha} refs/heads/test {'0' * 40}\n",
                                capture_output=True, text=True)
        if variant == "smudge":
            assert result.returncode != 0, variant
        else:
            assert result.returncode == 0, (variant, result.stderr)


def test_foreign_hooks_are_preserved(tmp_path):
    repo = repo_with_installer(tmp_path)
    hook = repo / ".git/hooks/pre-push"
    hook.write_text("foreign")
    result = install(repo)
    assert result.returncode != 0 and "чуж" in result.stdout
    assert install(repo, "--restore").returncode != 0
    assert hook.read_text() == "foreign"
    hook.unlink()
    hook.symlink_to(tmp_path / "missing")
    assert install(repo).returncode != 0
    assert install(repo, "--restore").returncode != 0
    assert os.readlink(hook) == str(tmp_path / "missing")


def test_push_checks_committed_tree_not_index(tmp_path):
    repo = repo_with_installer(tmp_path)
    checks = repo / ".github/checks"
    checks.mkdir(parents=True)
    for name in ("compiles", "composite_limits", "no_secrets", "no_absolute_paths",
                 "skill_length", "manifest_sha"):
        (checks / f"{name}.py").write_text("import pathlib\ncompile(pathlib.Path('bad.py').read_text(), 'bad.py', 'exec')\n")

    def git(*args, check=True):
        return subprocess.run(["git", "-C", str(repo), *args], check=check,
                              capture_output=True, text=True)

    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    git("remote", "add", "origin", str(remote))
    (repo / "bad.py").write_text("def broken(:\n")
    git("add", ".")
    git("commit", "-qm", "bad")
    (repo / "bad.py").write_text("x = 1\n")
    git("add", "bad.py")
    assert install(repo).returncode == 0
    result = git("push", "origin", "HEAD:refs/heads/test", check=False)
    assert result.returncode != 0, result.stderr
    assert "compiles.py" in result.stderr

    git("commit", "-qm", "clean")
    result = git("push", "origin", "HEAD:refs/heads/test", check=False)
    assert result.returncode == 0, result.stderr
    assert subprocess.run(["git", "--git-dir", str(remote), "rev-parse", "refs/heads/test"],
                          capture_output=True, text=True, check=True).stdout.strip() == git("rev-parse", "HEAD").stdout.strip()
    git("branch", "z-bad", "HEAD~1")
    result = git("push", "--all", "origin", check=False)
    assert result.returncode != 0 and "compiles.py" in result.stderr
    result = git("push", "origin", ":refs/heads/test", check=False)
    assert result.returncode == 0, result.stderr
    assert "удаление" in result.stdout

    linked = tmp_path / "linked worktree"
    git("worktree", "add", "-qb", "linked", str(linked))
    result = subprocess.run(["git", "-C", str(linked), "push", "origin", "HEAD:refs/heads/linked"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert install(linked, "--restore").returncode == 0
    assert install(linked).returncode == 0
    (linked / "install/git_pre_push.sh").unlink()
    subprocess.run(["git", "-C", str(linked), "add", "-u"], check=True)
    subprocess.run(["git", "-C", str(linked), "commit", "-qm", "without hook"], check=True)
    result = subprocess.run(["git", "-C", str(linked), "push", "origin", "HEAD:refs/heads/no-script"],
                            capture_output=True, text=True)
    assert result.returncode == 0 and "отсутствует" in result.stdout


def _fast_repo(tmp_path, fast_body):
    """Repo with passing guards, a fake fast runner and an origin/main ref."""
    repo = repo_with_installer(tmp_path)
    checks = repo / ".github/checks"
    checks.mkdir(parents=True)
    for name in ("compiles", "composite_limits", "no_secrets", "no_absolute_paths",
                 "skill_length", "manifest_sha"):
        (checks / f"{name}.py").write_text("pass\n")
    (checks / "run_fast_tests.py").write_text(fast_body)

    def git(*args, check=True):
        return subprocess.run(["git", "-C", str(repo), *args], check=check,
                              capture_output=True, text=True)

    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    git("add", ".")
    git("commit", "-qm", "fixture")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    sha = git("rev-parse", "HEAD").stdout.strip()
    return repo, sha, git


def _push_hook(repo, sha, ref="refs/heads/hh/test", **env):
    return subprocess.run(["sh", str(repo / "install/git_pre_push.sh")], cwd=repo,
                          input=f"refs/heads/test {sha} {ref} {'0' * 40}\n",
                          capture_output=True, text=True, env={**os.environ, **env})


def _worktree_count(git):
    return git("worktree", "list", "--porcelain").stdout.count("\nworktree ") + 1


# The hook runs the fast set in a clean environment: probe paths are baked into the body.
FAST_PROBE = """import os, pathlib, subprocess, sys
out = pathlib.Path(OUT_PATH)
top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
out.write_text("\\n".join([top, head, os.environ["HOME"], sys.stdin.read(), " ".join(sys.argv[1:])]))
sys.exit(EXIT_CODE)
"""


def _probe(out, rc=0):
    return FAST_PROBE.replace("OUT_PATH", repr(str(out))).replace("EXIT_CODE", str(rc))


def test_fast_tests_run_on_pushed_commit_in_temporary_worktree(tmp_path):
    probe = tmp_path / "probe.txt"
    repo, sha, git = _fast_repo(tmp_path, _probe(probe))
    (repo / "dirty.txt").write_text("local change not in the commit")
    result = _push_hook(repo, sha)
    assert result.returncode == 0, result.stderr
    top, head, home, stdin, argv = probe.read_text().split("\n")
    assert head == sha and os.path.realpath(top) != os.path.realpath(repo)
    assert home != os.environ.get("HOME") and stdin == ""
    assert argv == f"--base {sha}"
    assert not Path(top).exists()  # temporary worktree removed
    assert _worktree_count(git) == 1


def test_only_branches_without_ci_run_tests_before_push(tmp_path):
    """CI пропускает hh/* (test_pre_push_private_ci.py сверяет с ci.yml): там тесты идут здесь, у остальных веток — только в CI."""
    probe = tmp_path / "probe.txt"
    repo, sha, git = _fast_repo(tmp_path, _probe(probe, rc=1))
    for ref in ("refs/heads/test", "refs/heads/main", "refs/heads/fix/hh/x"):
        result = _push_hook(repo, sha, ref)
        assert result.returncode == 0 and "запустит CI" in result.stdout, result.stderr
        assert not probe.exists()
    for ref in ("refs/heads/hh/x", "refs/heads/HH/x", "refs/heads/Hh/x"):
        assert _push_hook(repo, sha, ref).returncode != 0 and probe.exists(), ref
        probe.unlink()


def test_red_fast_tests_cancel_the_push(tmp_path):
    repo, sha, git = _fast_repo(tmp_path, _probe(tmp_path / "probe.txt", rc=1))
    result = _push_hook(repo, sha)
    assert result.returncode != 0 and "быстрые тесты упали" in result.stderr
    assert _worktree_count(git) == 1


def test_fast_tests_switch_off_and_skips_are_reported(tmp_path):
    repo, sha, git = _fast_repo(tmp_path, "raise SystemExit(1)\n")
    result = _push_hook(repo, sha, HW_PREPUSH_FAST="0")
    assert result.returncode == 0 and "HW_PREPUSH_FAST=0" in result.stdout
    git("update-ref", "-d", "refs/remotes/origin/main")
    result = _push_hook(repo, sha)
    assert result.returncode == 0 and "нет origin/main" in result.stdout


def test_signal_during_fast_tests_cancels_the_push(tmp_path):
    marker = tmp_path / "started"
    body = ("import os, pathlib, time\n"
            f"pathlib.Path({str(marker)!r}).write_text('x')\n"
            "time.sleep(2)\n")
    repo, sha, git = _fast_repo(tmp_path, body)
    hook = subprocess.Popen(["sh", str(repo / "install/git_pre_push.sh")], cwd=repo,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=os.environ)
    hook.stdin.write(f"refs/heads/test {sha} refs/heads/hh/test {'0' * 40}\n")
    hook.stdin.close()
    deadline = time.monotonic() + 30
    while not marker.exists():
        assert time.monotonic() < deadline and hook.poll() is None
        time.sleep(0.05)
    hook.terminate()  # the fast run itself still exits 0
    assert hook.wait(timeout=30) != 0
    assert _worktree_count(git) == 1


def test_cleanup_failure_cancels_the_push(tmp_path):
    out = tmp_path / "locked.txt"
    body = ("import os, pathlib\n"
            "locked = pathlib.Path(os.environ['HOME']) / 'locked'\n"
            "(locked / 'sub').mkdir(parents=True)\n"
            "(locked / 'sub' / 'f').write_text('x')\n"
            "locked.chmod(0o500)\n"
            f"pathlib.Path({str(out)!r}).write_text(str(locked))\n")
    repo, sha, git = _fast_repo(tmp_path, body)
    try:
        result = _push_hook(repo, sha)
        assert result.returncode != 0 and "не удалось удалить временный каталог" in result.stderr
        assert _worktree_count(git) == 1  # the worktree itself was removed by address
    finally:
        if out.exists():
            locked = Path(out.read_text())
            locked.chmod(0o700)
            shutil.rmtree(locked.parents[1], ignore_errors=True)


def test_worktree_record_removed_when_tests_delete_the_directory(tmp_path):
    body = ("import os, shutil, subprocess\n"
            "top = subprocess.run(['git', 'rev-parse', '--show-toplevel'], capture_output=True,"
            " text=True).stdout.strip()\n"
            "os.chdir('/')\n"
            "shutil.rmtree(top)\n")
    repo, sha, git = _fast_repo(tmp_path, body)
    result = _push_hook(repo, sha)
    assert result.returncode == 0, result.stderr
    assert _worktree_count(git) == 1


def test_locked_worktree_with_relative_tmpdir_cancels_the_push(tmp_path):
    body = ("import subprocess\n"
            "subprocess.run(['git', 'worktree', 'lock', '--reason', 'test',"
            " subprocess.run(['git', 'rev-parse', '--show-toplevel'], capture_output=True,"
            " text=True).stdout.strip()], check=True)\n")
    repo, sha, git = _fast_repo(tmp_path, body)
    (repo / "reltmp").mkdir()
    result = _push_hook(repo, sha, TMPDIR="reltmp")
    try:
        assert result.returncode != 0 and "не удалось убрать временный worktree" in result.stderr
    finally:
        for line in git("worktree", "list", "--porcelain").stdout.splitlines()[1:]:
            if line.startswith("worktree "):
                path = line.split(" ", 1)[1]
                git("worktree", "unlock", path, check=False)
                git("worktree", "remove", "--force", path, check=False)


def test_fast_tests_run_in_a_clean_environment(tmp_path):
    body = ("import os, sys\n"
            "leaked = [k for k in ('PYTEST_ADDOPTS', 'PYTHONPATH', 'HW_CI_BASE_SHA', 'LEAK_PROBE')"
            " if k in os.environ]\n"
            "sys.exit(3 if leaked else 0)\n")
    repo, sha, git = _fast_repo(tmp_path, body)
    result = _push_hook(repo, sha, PYTEST_ADDOPTS="--collect-only", PYTHONPATH="/nowhere",
                        HW_CI_BASE_SHA="0" * 40, LEAK_PROBE="1")
    assert result.returncode == 0, result.stderr
