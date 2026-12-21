"""repo-split: export guards, PR guard, installer, runner units (canon: public-private-split).

Every case that a guard must stop is checked for the exact refusal; the pass cases need the
pinned gitleaks 8.30.1 and are skipped (named) when the host does not have it.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "repo-split"
EXPORT = TOOL / "export.sh"
GUARD = TOOL / "guard-pr.sh"
GITLEAKS_SHA = "88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509"
MARKER_IP = "203.0.113.77"  # TEST-NET-3, stands for a private host address


def _pinned_gitleaks() -> str | None:
    for p in (os.environ.get("REPO_SPLIT_TEST_GITLEAKS", ""), "/usr/local/lib/gitleaks-8.30.1",
              "/usr/local/lib/app-ci-gitleaks-8.30.1"):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            if hashlib.sha256(Path(p).read_bytes()).hexdigest() == GITLEAKS_SHA:
                return p
    return None


GITLEAKS = _pinned_gitleaks()
needs_gitleaks = pytest.mark.skipif(GITLEAKS is None, reason="pinned gitleaks 8.30.1 not on this host")
PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415478da63f8ffff3f0005fe02fea7d6a4a10000000049454e44ae426082")


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True, env=env)


def commit(repo: Path, msg: str, *paths: str) -> None:
    git(repo, "add", "-A", "-f", *(paths or ["."]))
    git(repo, "commit", "-q", "--allow-empty", "-m", msg)


@pytest.fixture
def pair(tmp_path: Path):
    """Private repo with app/ and private files, plus a bare public repo holding the split."""
    priv, pub = tmp_path / "private", tmp_path / "public.git"
    priv.mkdir()
    git(priv, "init", "-q", "-b", "main")
    (priv / "app").mkdir()
    (priv / "app" / "README.md").write_text("public app\n")
    (priv / "app" / "logo.png").write_bytes(PNG)
    (priv / "deploy").mkdir()
    (priv / "deploy" / "notes.md").write_text("private\n")
    (priv / ".github").mkdir()
    (priv / ".github" / "repo-split.conf").write_text("PUBLIC_REPO=example/public\nPREFIX=app\nDENY_PATHS_EXTRA=^site/\n")
    (priv / ".github" / "repo-split.deny").write_text(f"# markers\n{MARKER_IP.replace('.', chr(92) + '.')}\ninternal-db-name\n")
    commit(priv, "start")
    split = git(priv, "subtree", "split", "-q", "--prefix=app", "HEAD").stdout.strip()
    git(tmp_path, "init", "-q", "--bare", str(pub))
    git(priv, "push", "-q", str(pub), f"{split}:refs/heads/main")
    return priv, pub


def run_export(priv: Path, pub: Path, *args: str, gitleaks: str | None = "pinned", extra_env=None):
    env = {**os.environ, "PUBLIC_HTTPS": str(pub)}
    env.pop("REPO_SPLIT_CONF", None)
    env.pop("REPO_SPLIT_DENY", None)
    if gitleaks == "pinned":
        env["GITLEAKS_BIN"] = GITLEAKS or "/nonexistent-gitleaks"
    elif gitleaks:
        env["GITLEAKS_BIN"] = gitleaks
    env.update(extra_env or {})
    return subprocess.run([str(EXPORT), *args], cwd=priv, capture_output=True, text=True, errors="replace", env=env)


def refused(r: subprocess.CompletedProcess, text: str) -> None:
    assert r.returncode != 0, r.stderr
    assert "guards passed" not in r.stderr
    assert text in r.stderr, r.stderr


# ---------- export.sh: pass cases ----------

@needs_gitleaks
def test_clean_change_passes(pair):
    priv, pub = pair
    (priv / "app" / "README.md").write_text("public app v2\n")
    commit(priv, "docs: readme")
    r = run_export(priv, pub, "check", "HEAD")
    assert r.returncode == 0 and "guards passed" in r.stderr, r.stderr


@needs_gitleaks
def test_png_passes_and_private_side_is_not_exported(pair):
    priv, pub = pair
    (priv / "app" / "icon.png").write_bytes(PNG)
    commit(priv, "icon", "app")
    (priv / "deploy" / "notes.md").write_text(f"host {MARKER_IP}\n")
    commit(priv, "private notes", "deploy")
    r = run_export(priv, pub, "check", "HEAD")
    assert r.returncode == 0, r.stderr


# ---------- export.sh: refusals (no gitleaks needed: they stop earlier) ----------

@pytest.mark.parametrize("path,content,expect", [
    ("app/site/a.php", b"<?php\n", "forbidden paths would become public: site/a.php"),
    ("app/server.pem", b"k\n", "forbidden paths would become public: server.pem"),
    ("app/site/ф.php", b"x\n", "forbidden paths would become public: site/"),
    ("app/blob.bin", b"a\0b " + MARKER_IP.encode() + b"\n", "private addresses or keys in"),
    ("app/x.dat", b"a\0b\n", "binary file of a type not allowed in public: x.dat"),
    ("app/notes.txt", f"see {MARKER_IP}\n".encode(), "private addresses or keys in the diff"),
])
def test_refuses_file(pair, path, content, expect):
    priv, pub = pair
    target = priv / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    commit(priv, "add")
    refused(run_export(priv, pub, "check", "HEAD"), expect)


def test_refuses_marker_in_message_and_author(pair):
    priv, pub = pair
    (priv / "app" / "README.md").write_text("v2\n")
    commit(priv, f"deploy to {MARKER_IP}")
    refused(run_export(priv, pub, "check", "HEAD"), "private addresses or keys in the diff or a commit message")
    git(priv, "reset", "-q", "--hard", "HEAD~1")
    (priv / "app" / "README.md").write_text("v3\n")
    git(priv, "add", "-A")
    git(priv, "-c", "user.name=x", "-c", "user.email=ops@internal-db-name", "commit", "-q", "-m", "ok",
        "--author", "x <ops@internal-db-name>")
    refused(run_export(priv, pub, "check", "HEAD"), "private addresses or keys")


def test_refuses_diff_hiding_attribute(pair):
    priv, pub = pair
    (priv / ".git" / "info" / "attributes").write_text("*.txt -diff\n")
    (priv / "app" / "t.txt").write_text("token=whatever\n")
    commit(priv, "attr")
    refused(run_export(priv, pub, "check", "HEAD"), "would hide this file from the secret scan")


def test_refuses_big_file_added_then_removed(pair):
    priv, pub = pair
    (priv / "app" / "big.txt").write_text("a" * (5 * 1024 * 1024 + 10))
    commit(priv, "big")
    (priv / "app" / "big.txt").unlink()
    commit(priv, "unbig")
    refused(run_export(priv, pub, "check", "HEAD"), "file over 5 MB in the history to publish: big.txt")


def test_refuses_private_path_added_only_in_merge(pair):
    priv, pub = pair
    git(priv, "checkout", "-q", "-b", "side")
    (priv / "app" / "AGENTS.md").write_text("side\n")
    commit(priv, "side")
    git(priv, "checkout", "-q", "main")
    git(priv, "merge", "-q", "--no-commit", "--no-ff", "side")
    (priv / "app" / "site").mkdir()
    (priv / "app" / "site" / "internal.php").write_text("<?php\n")
    commit(priv, "merge side")
    refused(run_export(priv, pub, "check", "HEAD"), "forbidden paths would become public: site/internal.php")


def test_refuses_unknown_binary_added_only_in_merge(pair):
    priv, pub = pair
    git(priv, "checkout", "-q", "-b", "side")
    (priv / "app" / "AGENTS.md").write_text("side\n")
    commit(priv, "side")
    git(priv, "checkout", "-q", "main")
    git(priv, "merge", "-q", "--no-commit", "--no-ff", "side")
    (priv / "app" / "evil.dat").write_bytes(b"a\0b\n")
    commit(priv, "merge side")
    refused(run_export(priv, pub, "check", "HEAD"), "binary file of a type not allowed in public: evil.dat")


def test_refuses_newline_name_faking_extension(pair):
    priv, pub = pair
    (priv / "app" / "x.png\nevil.dat").write_bytes(b"a\0b\n")
    commit(priv, "nl")
    refused(run_export(priv, pub, "check", "HEAD"), "binary file of a type not allowed in public")


def test_refuses_type_change_to_unknown_binary(pair):
    priv, pub = pair
    os.symlink("README.md", priv / "app" / "link")
    commit(priv, "link")
    (priv / "app" / "link").unlink()
    (priv / "app" / "link").write_bytes(b"a\0b\n")
    commit(priv, "type change")
    refused(run_export(priv, pub, "check", "HEAD"), "binary file of a type not allowed in public: link")


def test_tampered_gitleaks_binary_is_refused(pair, tmp_path):
    priv, pub = pair
    fake = tmp_path / "gitleaks"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    (priv / "app" / "README.md").write_text("v2\n")
    commit(priv, "docs")
    refused(run_export(priv, pub, "check", "HEAD", gitleaks=str(fake)), "sha256 mismatch")


@pytest.mark.parametrize("deny", ["", "# only a comment\n\n"])
def test_refuses_without_private_markers(pair, deny):
    priv, pub = pair
    (priv / ".github" / "repo-split.deny").write_text(deny)
    refused(run_export(priv, pub, "check", "HEAD"), "repo-split.deny")


def test_refuses_bad_public_repo_name(pair):
    priv, pub = pair
    (priv / ".github" / "repo-split.conf").write_text("PUBLIC_REPO=evil;rm\nPREFIX=app\n")
    refused(run_export(priv, pub, "check", "HEAD"), "PUBLIC_REPO")


@pytest.mark.parametrize("pattern", ['*"log -m --root -p"*', '*"diff -z"*', '*"diff --no-renames"*', '*"--raw"*'])
def test_failing_git_stops_the_export(pair, tmp_path, pattern):
    priv, pub = pair
    (priv / "app" / "README.md").write_text("v2\n")
    commit(priv, "docs")
    shim = tmp_path / "shim"
    shim.mkdir()
    real = shutil.which("git")
    (shim / "git").write_text(f'#!/bin/sh\ncase "$*" in {pattern}) echo boom >&2; exit 3;; esac\nexec {real} "$@"\n')
    (shim / "git").chmod(0o755)
    r = run_export(priv, pub, "check", "HEAD", extra_env={"PATH": f"{shim}:{os.environ['PATH']}"})
    assert r.returncode != 0 and "guards passed" not in r.stderr, r.stderr


# ---------- export.sh: refusals that need gitleaks ----------

TOKEN = "gh" + "p_" + "Ab3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3z5A"


@needs_gitleaks
def test_refuses_token_in_commit_message(pair):
    priv, pub = pair
    (priv / "app" / "README.md").write_text("v2\n")
    commit(priv, f"fix: {TOKEN}")
    refused(run_export(priv, pub, "check", "HEAD"), "commit message or author field")


@needs_gitleaks
def test_refuses_token_in_text_replacing_binary(pair):
    priv, pub = pair
    (priv / "app" / "logo.png").write_text(f"token={TOKEN}\n")
    commit(priv, "swap")
    refused(run_export(priv, pub, "check", "HEAD"), "text file that replaced a binary one")


# ---------- guard-pr.sh ----------

def guard(priv: Path, base: str, head: str):
    env = {**os.environ}
    env.pop("REPO_SPLIT_CONF", None)
    return subprocess.run([str(GUARD), base, head], cwd=priv, capture_output=True, text=True, errors="replace", env=env)


def test_guard_public_only_with_update_from_main(pair):
    priv, _ = pair
    git(priv, "checkout", "-q", "-b", "pr")
    (priv / "app" / "README.md").write_text("pr\n")
    commit(priv, "app only")
    git(priv, "checkout", "-q", "main")
    (priv / "deploy" / "x.md").write_text("main moved\n")
    commit(priv, "private on main")
    git(priv, "checkout", "-q", "pr")
    git(priv, "merge", "-q", "--no-ff", "main", "-m", "update branch")
    r = guard(priv, "main", "pr")
    assert r.returncode == 0 and r.stdout.strip() == "public=true", r.stderr


def test_guard_private_only(pair):
    priv, _ = pair
    git(priv, "checkout", "-q", "-b", "pr")
    (priv / "deploy" / "x.md").write_text("p\n")
    commit(priv, "private")
    r = guard(priv, "main", "pr")
    assert r.returncode == 0 and r.stdout.strip() == "public=false", r.stderr


def test_guard_refuses_mixed_commit_reverted_later(pair):
    priv, _ = pair
    git(priv, "checkout", "-q", "-b", "pr")
    (priv / "app" / "README.md").write_text("pr\n")
    (priv / "deploy" / "secret-plan.md").write_text("p\n")
    commit(priv, "both sides")
    (priv / "deploy" / "secret-plan.md").unlink()
    commit(priv, "drop private part")
    refused(guard(priv, "main", "pr"), "Commits that change app/ and private files together")


def test_guard_refuses_move_into_prefix_with_non_ascii_name(pair):
    priv, _ = pair
    git(priv, "checkout", "-q", "-b", "pr")
    git(priv, "mv", "deploy/notes.md", "app/корзина.md")
    commit(priv, "move")
    refused(guard(priv, "main", "pr"), "changes app/ (public) and private files together")



def test_guard_newline_directory_is_not_public(pair):
    """A private directory named "<newline>app" must not split into a public-looking "app/..."."""
    priv, _ = pair
    git(priv, "checkout", "-q", "-b", "pr")
    (priv / "\napp").mkdir()
    (priv / "\napp" / "plan.md").write_text("private\n")
    (priv / "app" / "README.md").write_text("pr\n")
    commit(priv, "both sides, disguised")
    refused(guard(priv, "main", "pr"), "changes app/ (public) and private files together")


def _snapshot_conf(priv: Path) -> None:
    (priv / ".github" / "repo-split.conf").write_text(
        "PUBLIC_REPO=example/public\nPREFIX=app\nSCHEME=snapshot\n")


def test_guard_refuses_root_public_snapshot_under_snapshot_scheme(pair):
    """Круг 2: маркер открытой копии не входит ни в один PR — проверка до раннего exit 0
    для SCHEME=snapshot (сторону определяет HW_SPLIT_SIDE, а не файл в дереве)."""
    priv, _ = pair
    git(priv, "checkout", "-q", "-b", "pr")
    _snapshot_conf(priv)
    (priv / "PUBLIC_SNAPSHOT").write_text("выгрузка открытой копии\n")
    commit(priv, "marker")
    refused(guard(priv, "main", "pr"), "PUBLIC_SNAPSHOT")


def test_guard_refuses_root_public_snapshot_symlink(pair):
    """Симлинк в корне с именем PUBLIC_SNAPSHOT (даже битый) — тоже отказ."""
    priv, _ = pair
    git(priv, "checkout", "-q", "-b", "pr")
    _snapshot_conf(priv)
    (priv / "PUBLIC_SNAPSHOT").symlink_to("app/README.md")
    commit(priv, "marker link")
    refused(guard(priv, "main", "pr"), "PUBLIC_SNAPSHOT")


def test_guard_snapshot_scheme_without_marker_passes(pair):
    """Обычный PR при SCHEME=snapshot — прежний ранний exit 0 с public=true."""
    priv, _ = pair
    git(priv, "checkout", "-q", "-b", "pr")
    _snapshot_conf(priv)
    (priv / "deploy" / "x.md").write_text("p\n")
    commit(priv, "private")
    r = guard(priv, "main", "pr")
    assert r.returncode == 0 and r.stdout.strip() == "public=true", r.stderr

# ---------- repo_split.py ----------

def rs(*args: str):
    return subprocess.run([sys.executable, str(TOOL / "repo_split.py"), *args], capture_output=True, text=True)


def test_install_renders_and_is_idempotent(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q")
    args = ("install", str(repo), "--public", "o/pub", "--prefix", "app", "--key-label", "demo-key")
    r = rs(*args)
    assert r.returncode == 0, r.stderr
    for wf in ("public-preview.yml", "public-export.yml"):
        text = (repo / ".github" / "workflows" / wf).read_text()
        assert "__" not in text and "[self-hosted, demo-key]" in text
    assert (repo / ".github" / "repo-split.conf").read_text() == "PUBLIC_REPO=o/pub\nPREFIX=app\n"
    assert "export-guard" in (repo / ".github" / "merge-gate.toml").read_text()
    assert rs(*args).returncode == 0
    assert rs("status", str(repo)).returncode == 0


def _preview_jobs(text):
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load(text)["jobs"]


def _check_split_wait(jobs, key, wait):
    push, waiting, ci = jobs["push-preview"], jobs["wait-preview"], jobs["public-ci"]
    assert push["runs-on"] == ci["runs-on"] == ["self-hosted", key]
    assert waiting["runs-on"] == ["self-hosted", wait]
    # no job on the runner with the key waits for the public run
    for name, job in jobs.items():
        if name != "wait-preview":
            assert "actions/runs" not in str(job) and "sleep" not in str(job) and job["timeout-minutes"] <= 15
    # the waiting job has neither the key nor code
    assert "secrets." not in str(waiting) and "uses" not in {k for s in waiting["steps"] for k in s}
    # skipped counts as passed: the required job runs whenever a preview is due, whatever came before
    assert set(ci["needs"]) == {"export-guard", "push-preview", "wait-preview"}
    assert ci["if"] == "always() && " + push["if"] and waiting["if"] == push["if"]
    assert "cancelled()" not in str(ci["if"]) and "continue-on-error" not in str(jobs)


def test_install_puts_the_wait_on_its_own_runner(tmp_path):
    cases = ((("--wait-label", "demo-wait"), "demo-wait"), ((), "demo-key"))
    for i, (extra, wait) in enumerate(cases):
        repo = tmp_path / str(i)
        repo.mkdir()
        git(repo, "init", "-q")
        r = rs("install", str(repo), "--public", "o/pub", "--prefix", "app", "--key-label", "demo-key", *extra)
        assert r.returncode == 0, r.stderr
        _check_split_wait(_preview_jobs((repo / ".github/workflows/public-preview.yml").read_text()), "demo-key", wait)


def _run_step(job, env):
    text = (TOOL / "templates" / "private" / "public-preview.yml").read_text()
    step = _preview_jobs(text)[job]["steps"][0]
    bound = {"PUSHED": "needs.push-preview.result", "WAITED": "needs.wait-preview.result",
             "PUBLIC_REPO": "needs.push-preview.outputs.repo", "TIP": "needs.push-preview.outputs.tip"}
    assert step["env"] == {name: "${{ " + bound[name] + " }}" for name in env}
    return subprocess.run(["bash", "-e", "-c", step["run"]], capture_output=True, text=True, check=False,
                          env={"PATH": os.environ["PATH"], **env}).returncode


RESULTS = ("success", "failure", "cancelled", "skipped", "")


@pytest.mark.parametrize("pushed", RESULTS)
@pytest.mark.parametrize("waited", RESULTS)
def test_public_ci_passes_only_after_a_successful_wait(pushed, waited):
    ok = pushed == waited == "success"
    assert (_run_step("public-ci", {"PUSHED": pushed, "WAITED": waited}) == 0) is ok


@pytest.mark.parametrize("repo,tip,ok", [("o/pub", "a" * 40, True), ("", "a" * 40, False), ("o/pub", "", False)])
def test_wait_needs_a_pushed_commit(repo, tip, ok):
    assert (_run_step("wait-preview", {"PUBLIC_REPO": repo, "TIP": tip}) == 0) is ok


def test_install_refuses_conflict_without_writing(tmp_path):
    repo = tmp_path / "r"
    (repo / ".github" / "workflows").mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / ".github" / "workflows" / "public-export.yml").write_text("mine\n")
    r = rs("install", str(repo), "--public", "o/pub", "--prefix", "app", "--key-label", "k")
    assert r.returncode != 0
    assert not (repo / "tools").exists() and not (repo / ".github" / "repo-split.conf").exists()


def test_install_rejects_bad_label(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q")
    assert rs("install", str(repo), "--public", "o/pub", "--prefix", "app", "--key-label", "a b").returncode != 0
    assert rs("install", str(repo), "--public", "o/pub", "--prefix", "app", "--key-label", "k",
              "--wait-label", "a b").returncode != 0


def test_status_reports_drift(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q")
    rs("install", str(repo), "--public", "o/pub", "--prefix", "app", "--key-label", "k")
    p = repo / "tools" / "repo-split" / "export.sh"
    p.write_text(p.read_text() + "\n# local edit\n")
    r = rs("status", str(repo))
    assert r.returncode == 1 and "drift" in r.stdout


def test_measure_closed_share(pair):
    priv, _ = pair
    r = rs("measure", str(priv), "--prefix", "app")
    data = json.loads(r.stdout)
    assert data["files_total"] == 5 and data["files_closed"] == 3


def test_public_settings_plan_lists_third_party_owners(tmp_path):
    wf = tmp_path / "wf"
    wf.mkdir()
    (wf / "a.yml").write_text("steps:\n  - uses: actions/checkout@abc\n  - uses: subosito/flutter-action@def\n"
                              "  - uses: ./.github/workflows/b.yml\n  - uses: org/repo/sub/path@1\n")
    r = rs("public-settings", "o/pub", "--workflows", str(wf))
    plan = json.loads(r.stdout)
    assert plan["actions/permissions/selected-actions"]["patterns_allowed"] == ["org/repo@*", "subosito/flutter-action@*"]
    assert plan["repo"]["pull_request_creation_policy"] == "collaborators_only"


def test_public_settings_apply_needs_preimage():
    assert rs("public-settings", "o/pub", "--apply").returncode != 0



@pytest.mark.parametrize("where", ["dir", "dangling-file"])
def test_install_refuses_symlinks_out_of_repo(tmp_path, where):
    repo, outside = tmp_path / "r", tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    git(repo, "init", "-q")
    if where == "dir":
        (repo / "tools").mkdir()
        (repo / "tools" / "repo-split").symlink_to(outside)
    else:
        (repo / ".github").mkdir()
        (repo / ".github" / "repo-split.conf").symlink_to(outside / "conf")
    r = rs("install", str(repo), "--public", "o/pub", "--prefix", "app", "--key-label", "k")
    assert r.returncode != 0 and "symbolic link" in r.stderr, r.stderr
    assert list(outside.iterdir()) == []
    assert not (repo / ".github" / "workflows").exists()


def fake_gh(tmp_path: Path, allowed: str, sticks_after: int = 1) -> tuple[Path, Path]:
    """A gh stand-in that logs every call, keeps the allow list it was given, and shows
    pull_request_creation_policy=collaborators_only only from the PATCH number sticks_after on."""
    bin_dir, log = tmp_path / "bin", tmp_path / "gh.log"
    state, patches = tmp_path / "selected.json", tmp_path / "patches"
    bin_dir.mkdir()
    script = bin_dir / "gh"
    script.write_text(f"""#!/usr/bin/env bash
echo "$*" >> {log}
case "$*" in
  *-X\\ PATCH*) cat >/dev/null; echo x >> {patches}; echo '{{}}' ;;
  *-X\\ PUT*selected-actions*) cat > {state}; echo '{{}}' ;;
  *-X*) cat >/dev/null; echo '{{}}' ;;
  *selected-actions*) if [ -f {state} ]; then cat {state}; else echo '{{"github_owned_allowed": true, "patterns_allowed": ["old/action@*"]}}'; fi ;;
  *actions/permissions/workflow*) echo '{{"default_workflow_permissions": "read", "can_approve_pull_request_reviews": false}}' ;;
  *actions/permissions*) if [ -f {state} ]; then a=selected; else a={allowed}; fi; echo "{{\\"enabled\\": true, \\"allowed_actions\\": \\"$a\\"}}" ;;
  *) n=$(cat {patches} 2>/dev/null | wc -l); p=all; [ "$n" -ge {sticks_after} ] && p=collaborators_only
     echo "{{\\"has_issues\\": false, \\"has_wiki\\": false, \\"pull_request_creation_policy\\": \\"$p\\"}}" ;;
esac
""")
    script.chmod(0o755)
    return bin_dir, log


def rs_env(env_path: str, *args: str):
    return subprocess.run([sys.executable, str(TOOL / "repo_split.py"), *args], capture_output=True, text=True,
                          env={**os.environ, "PATH": env_path, "REPO_SPLIT_SETTLE_S": "0"})


def test_public_settings_preimage_keeps_allow_list(tmp_path):
    bin_dir, log = fake_gh(tmp_path, "selected")
    pre = tmp_path / "pre.json"
    r = rs_env(f"{bin_dir}:{os.environ['PATH']}", "public-settings", "o/pub", "--apply", "--preimage", str(pre))
    assert r.returncode == 0, r.stderr
    assert json.loads(pre.read_text())["actions/permissions/selected-actions"]["patterns_allowed"] == ["old/action@*"]


def test_public_settings_never_overwrites_a_preimage(tmp_path):
    bin_dir, log = fake_gh(tmp_path, "all")
    pre = tmp_path / "pre.json"
    pre.write_text("first state\n")
    r = rs_env(f"{bin_dir}:{os.environ['PATH']}", "public-settings", "o/pub", "--apply", "--preimage", str(pre))
    assert r.returncode != 0 and pre.read_text() == "first state\n"
    assert "-X" not in log.read_text()


def test_public_settings_sends_the_policy_again_until_it_holds(tmp_path):
    bin_dir, log = fake_gh(tmp_path, "all", sticks_after=2)
    r = rs_env(f"{bin_dir}:{os.environ['PATH']}", "public-settings", "o/pub", "--apply", "--preimage", str(tmp_path / "pre.json"))
    assert r.returncode == 0, r.stderr
    assert log.read_text().count("-X PATCH") == 2
    assert "attempt 1 of 4" in r.stderr


def test_public_settings_fails_when_the_policy_never_holds(tmp_path):
    bin_dir, log = fake_gh(tmp_path, "all", sticks_after=99)
    r = rs_env(f"{bin_dir}:{os.environ['PATH']}", "public-settings", "o/pub", "--apply", "--preimage", str(tmp_path / "pre.json"))
    assert r.returncode != 0 and "still differs after 4 attempts" in r.stderr, r.stderr
    assert "repo.pull_request_creation_policy" in r.stderr
    assert log.read_text().count("-X PATCH") == 4

def test_public_settings_number_is_not_a_flag(tmp_path):
    """0 == False in Python: a read back of 0 for has_issues must not pass."""
    bin_dir, log = fake_gh(tmp_path, "all")
    script = bin_dir / "gh"
    script.write_text(script.read_text().replace('\\"has_issues\\": false', '\\"has_issues\\": 0'))
    r = rs_env(f"{bin_dir}:{os.environ['PATH']}", "public-settings", "o/pub", "--apply", "--preimage", str(tmp_path / "pre.json"))
    assert r.returncode != 0 and "repo.has_issues" in r.stderr, r.stderr


# ---------- runner/provision.sh (dry run) ----------

def provision(dest: Path, name: str, label: str, user: str, hide: str | None = "/srv/other-project-data\n"):
    if hide is not None:
        (dest / "etc" / "repo-split").mkdir(parents=True, exist_ok=True)
        (dest / "etc" / "repo-split" / "hide-paths").write_text(hide)
    return subprocess.run([str(TOOL / "runner" / "provision.sh"), "--repo", "o/priv", "--name", name,
                           "--label", label, "--user", user, "--dry-run", str(dest)],
                          capture_output=True, text=True)


def test_provision_isolates_runners_from_each_other(tmp_path):
    units = tmp_path / "etc" / "systemd" / "system"
    other = units / "actions.runner.o-other.x.service.d"
    other.mkdir(parents=True)
    (units / "actions.runner.o-other.x.service").write_text("[Unit]\nDescription=other project\n")
    (other / "isolation.conf").write_text("[Service]\nReadWritePaths=/var/lib/other\n")
    assert provision(tmp_path, "key-1", "k", "demo-ci").returncode == 0
    assert provision(tmp_path, "pr-1", "p", "demo-ci-pr").returncode == 0
    key = (units / "actions.runner.o-priv.key-1.service.d" / "20-other-runners.conf").read_text()
    pr = (units / "actions.runner.o-priv.pr-1.service.d" / "20-other-runners.conf").read_text()
    assert "-/var/lib/demo-ci-pr" in key and "-/var/lib/demo-ci " not in key
    assert "-/var/lib/demo-ci" in pr
    assert not (other / "20-other-runners.conf").exists()
    iso = (units / "actions.runner.o-priv.pr-1.service.d" / "isolation.conf").read_text()
    for needle in ("ProtectProc=invisible", "ProtectSystem=strict", "IPAddressDeny=localhost", "-/opt", "ReadWritePaths=/var/lib/demo-ci-pr"):
        assert needle in iso
    assert "KillMode=control-group" in (units / "actions.runner.o-priv.pr-1.service").read_text()


def test_provision_rejects_bad_arguments(tmp_path):
    assert provision(tmp_path, "pr 1", "p", "u").returncode != 0
    assert provision(tmp_path, "pr-1", "p", "Root").returncode != 0



def test_provision_never_overwrites_an_existing_unit(tmp_path):
    units = tmp_path / "etc" / "systemd" / "system"
    units.mkdir(parents=True)
    foreign = units / "actions.runner.o-priv.pr-1.service"
    foreign.write_text("[Unit]\nDescription=someone else\n")
    r = provision(tmp_path, "pr-1", "p", "demo-ci-pr")
    assert r.returncode == 2 and "already exists" in r.stderr, r.stderr
    assert foreign.read_text() == "[Unit]\nDescription=someone else\n"
    assert not (units / "actions.runner.o-priv.pr-1.service.d").exists()


def test_provision_refuses_dangling_unit_link(tmp_path):
    units = tmp_path / "etc" / "systemd" / "system"
    units.mkdir(parents=True)
    target = tmp_path / "elsewhere.service"
    (units / "actions.runner.o-priv.pr-1.service").symlink_to(target)
    r = provision(tmp_path, "pr-1", "p", "demo-ci-pr")
    assert r.returncode == 2 and "already exists" in r.stderr, r.stderr
    assert not target.exists()

def test_provision_needs_the_host_hide_list(tmp_path):
    r = provision(tmp_path, "pr-1", "p", "demo-ci-pr", hide=None)
    assert r.returncode == 2 and "hide-paths is missing" in r.stderr, r.stderr
    r = provision(tmp_path, "pr-1", "p", "demo-ci-pr", hide="# only a comment\nrelative/path\n")
    assert r.returncode == 2 and "hide-paths is missing" in r.stderr, r.stderr


def test_provision_hides_host_listed_paths(tmp_path):
    assert provision(tmp_path, "pr-1", "p", "demo-ci-pr").returncode == 0
    iso = (tmp_path / "etc/systemd/system/actions.runner.o-priv.pr-1.service.d/isolation.conf").read_text()
    assert "-/srv/other-project-data" in iso


def test_export_keeps_callers_git_config(pair):
    """GIT_CONFIG_COUNT from the caller (e.g. protocol.file.allow=never) stays in force."""
    priv, pub = pair
    r = run_export(priv, pub, "check", "HEAD", gitleaks=None,
                   extra_env={"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.file.allow",
                              "GIT_CONFIG_VALUE_0": "never"})
    assert r.returncode != 0 and "guards passed" not in r.stderr
    assert "transport 'file' not allowed" in r.stderr, r.stderr


@pytest.mark.parametrize("count", ["010", "x", "-1"])
def test_export_refuses_a_count_bash_and_git_read_differently(pair, count):
    """010 is ten settings for git but octal 8 for bash: index 9 would be lost."""
    priv, pub = pair
    r = run_export(priv, pub, "check", "HEAD", gitleaks=None, extra_env={"GIT_CONFIG_COUNT": count})
    assert r.returncode != 0 and "plain decimal number" in r.stderr, r.stderr


# ---------- export.sh: round 2 (Codex review of PR 855) ----------

def test_refuses_original_commit_kept_by_split(pair):
    """Prefix deleted and restored on a branch: subtree split keeps an original commit as parent."""
    priv, pub = pair
    git(priv, "checkout", "-q", "-b", "side")
    git(priv, "rm", "-q", "-r", "app")
    commit(priv, "drop app")
    (priv / "app").mkdir()
    (priv / "app" / "README.md").write_text("back\n")
    commit(priv, "restore app")
    git(priv, "checkout", "-q", "main")
    (priv / "deploy" / "notes.md").write_text("private v2\n")
    commit(priv, "private work")
    git(priv, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    split = git(priv, "subtree", "split", "-q", "--prefix=app", "HEAD").stdout.strip()
    originals = git(priv, "rev-list", split).stdout.split()
    own = set(git(priv, "rev-list", "HEAD").stdout.split())
    if not own.intersection(originals):
        pytest.skip("this git version rewrites every commit of the split")
    refused(run_export(priv, pub, "check", "HEAD"), "original private commit")


@needs_gitleaks
def test_refuses_forbidden_name_with_invalid_utf8(pair):
    priv, pub = pair
    with open(os.path.join(os.fsencode(priv / "app"), b"x\xff.pem"), "wb") as f:
        f.write(b"not a key\n")
    commit(priv, "odd name", "app")
    refused(run_export(priv, pub, "check", "HEAD", extra_env={"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}),
            "forbidden paths")


@needs_gitleaks
def test_inline_gitleaks_allow_does_not_hide_a_secret(pair):
    priv, pub = pair
    (priv / "app" / "config.md").write_text(f"token={TOKEN} # gitleaks:allow\n")
    commit(priv, "config")
    refused(run_export(priv, pub, "check", "HEAD"), "gitleaks found a secret")


@needs_gitleaks
@pytest.mark.parametrize("where", [".gitleaks.toml", "app/.gitleaks.toml"])
def test_gitleaks_config_in_the_commit_does_not_weaken_the_scan(pair, where):
    """Ревью безопасности (example deployment): без --config gitleaks берёт .gitleaks.toml из
    сканируемого каталога, то есть из проверяемого коммита — тот мог разрешить свой секрет."""
    priv, pub = pair
    (priv / where).write_text("[extend]\nuseDefault = true\n[allowlist]\npaths = ['.*']\n")
    (priv / "app" / "config.md").write_text(f"token={TOKEN}\n")
    commit(priv, "config with own allowlist")
    refused(run_export(priv, pub, "check", "HEAD"), "gitleaks found a secret")


IGNORE_TOKEN = "app/config.md:github-pat:1\nconfig.md:github-pat:1\n"


@needs_gitleaks
@pytest.mark.parametrize("committed", [True, False], ids=["committed", "work-tree-only"])
def test_gitleaksignore_in_the_checkout_does_not_hide_a_secret(pair, tmp_path, committed):
    """Ревью безопасности (example deployment): gitleaks сам читает .gitleaksignore из корня
    скана и из рабочего каталога, даже рядом с --gitleaks-ignore-path."""
    priv, pub = pair
    (priv / ".gitleaksignore").write_text(IGNORE_TOKEN)
    (priv / "app" / "config.md").write_text(f"token={TOKEN}\n")
    if committed:
        commit(priv, "secret with its own ignore list")
    else:
        commit(priv, "secret", "app/config.md")
    trusted = tmp_path / "trusted-ignore"
    trusted.write_text("")
    refused(run_export(priv, pub, "check", "HEAD", extra_env={"GITLEAKS_IGNORE": str(trusted)}),
            "gitleaks found a secret")


@needs_gitleaks
def test_relative_gitleaks_bin_still_scans(pair):
    """GITLEAKS_BIN задан относительно каталога запуска: после cd в пустой каталог скан
    всё равно находит бинарь и секрет (заметка ревью #899)."""
    priv, pub = pair
    # копия бинаря рядом с репо: путь «../glbin/gitleaks» не поднимается до корня ФС и
    # из другого каталога не разрешается случайно
    bindir = priv.parent / "glbin"
    bindir.mkdir()
    shutil.copy2(GITLEAKS, bindir / "gitleaks")
    rel = os.path.relpath(bindir / "gitleaks", priv)
    assert not rel.startswith("../../")
    (priv / "app" / "README.md").write_text("public app v2\n")
    commit(priv, "docs: readme")
    r = run_export(priv, pub, "check", "HEAD", gitleaks=rel)
    assert r.returncode == 0 and "guards passed" in r.stderr, r.stderr
    (priv / "app" / "config.md").write_text(f"token={TOKEN}\n")
    commit(priv, "leak")
    refused(run_export(priv, pub, "check", "HEAD", gitleaks=rel), "gitleaks found a secret")


@needs_gitleaks
def test_trusted_gitleaks_ignore_still_applies(pair, tmp_path):
    priv, pub = pair
    (priv / "app" / "config.md").write_text(f"token={TOKEN}\n")
    commit(priv, "known test token")
    trusted = tmp_path / "trusted-ignore"
    trusted.write_text(IGNORE_TOKEN)
    r = run_export(priv, pub, "check", "HEAD", extra_env={"GITLEAKS_IGNORE": str(trusted)})
    assert r.returncode == 0 and "guards passed" in r.stderr, r.stderr


@needs_gitleaks
@pytest.mark.parametrize("payload", [b"PK\x03\x04archive\0data", PNG + b"PK\x03\x04hidden\0zip"],
                         ids=["zip-named-png", "zip-appended-to-png"])
def test_refuses_binary_that_is_not_its_format(pair, payload):
    priv, pub = pair
    (priv / "app" / "image.png").write_bytes(payload)
    commit(priv, "image")
    refused(run_export(priv, pub, "check", "HEAD"), "not its declared format")



@needs_gitleaks
def test_image_with_wrong_image_extension_passes(pair):
    """Real projects keep JPEGs under .png and PNGs under .webp: any real image is fine."""
    priv, pub = pair
    (priv / "app" / "photo.png").write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00body\x00\xff\xd9")
    (priv / "app" / "pic.webp").write_bytes(PNG)
    commit(priv, "mislabeled images")
    r = run_export(priv, pub, "check", "HEAD")
    assert r.returncode == 0 and "guards passed" in r.stderr, r.stderr

@needs_gitleaks
def test_init_checks_full_history_of_a_new_repo(tmp_path, pair):
    priv, _ = pair
    empty = tmp_path / "empty.git"
    git(tmp_path, "init", "-q", "--bare", str(empty))
    r = run_export(priv, empty, "init")
    assert r.returncode == 0 and "guards passed" in r.stderr, r.stderr
    (priv / "app" / "old.md").write_text(f"host {MARKER_IP}\n")
    commit(priv, "old marker")
    (priv / "app" / "old.md").unlink()
    commit(priv, "remove marker")
    refused(run_export(priv, empty, "init"), "private addresses")



def test_init_checks_root_commit_even_with_showroot_off(tmp_path):
    priv, empty = tmp_path / "private", tmp_path / "empty.git"
    priv.mkdir()
    git(priv, "init", "-q", "-b", "main")
    git(priv, "config", "log.showRoot", "false")
    (priv / "app").mkdir()
    (priv / "app" / "dump.bin").write_bytes(f"\0host {MARKER_IP}\0".encode())
    (priv / "app" / "README.md").write_text("public\n")
    (priv / ".github").mkdir()
    (priv / ".github" / "repo-split.conf").write_text("PUBLIC_REPO=example/public\nPREFIX=app\n")
    (priv / ".github" / "repo-split.deny").write_text(MARKER_IP.replace(".", "\\.") + "\n")
    commit(priv, "start")
    (priv / "app" / "dump.bin").unlink()
    commit(priv, "remove dump")
    git(tmp_path, "init", "-q", "--bare", str(empty))
    refused(run_export(priv, empty, "init"), "private addresses")


def test_init_refuses_repo_with_other_branches(tmp_path, pair):
    priv, _ = pair
    other = tmp_path / "other.git"
    git(tmp_path, "init", "-q", "--bare", str(other))
    git(priv, "push", "-q", str(other), "HEAD:refs/heads/master")
    refused(run_export(priv, other, "init"), "not empty")

def test_init_refuses_when_public_main_exists(pair):
    priv, pub = pair
    refused(run_export(priv, pub, "init"), "public main already exists")


@needs_gitleaks
def test_failed_fetch_does_not_reuse_a_stale_public_main(tmp_path, pair):
    priv, pub = pair
    assert run_export(priv, pub, "check", "HEAD").returncode == 0
    r = run_export(priv, tmp_path / "missing.git", "check", "HEAD")
    assert r.returncode != 0 and "guards passed" not in r.stderr, r.stderr


@needs_gitleaks
def test_gitleaks_ignores_a_broken_config_in_a_clean_commit(pair):
    """Ревью #898: отказ выше мог прийти и от ошибки чтения конфига. Битый .gitleaks.toml в
    чистом коммите не мешает: значит, конфиг из коммита gitleaks не читает вовсе."""
    priv, pub = pair
    (priv / ".gitleaks.toml").write_text("[[[ not toml\n")
    (priv / "app" / "README.md").write_text("public app v2\n")
    commit(priv, "broken gitleaks config")
    r = run_export(priv, pub, "check", "HEAD")
    assert r.returncode == 0 and "guards passed" in r.stderr, r.stderr
