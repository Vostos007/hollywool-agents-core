#!/usr/bin/env python3
"""repo-split: one private repo + one public repo, linked by a guarded export (canon:
public-private-split). Single source of the mechanics; projects carry a pinned copy.

  repo_split.py install <private-repo> --public OWNER/NAME --prefix DIR --key-label LABEL
                        [--wait-label LABEL] [--gitleaks-bin PATH]
      copy export.sh and guard-pr.sh into <repo>/tools/repo-split/, render the private workflows,
      write .github/repo-split.conf, a .github/repo-split.deny skeleton (never overwritten) and
      .github/merge-gate.toml. Refuses to overwrite a different existing workflow or conf.
  repo_split.py status <private-repo>
      pinned copy vs this source: ok, or which files drifted (exit 1).
  repo_split.py measure <repo> --prefix DIR
      share of the tracked tree outside the prefix, by files and bytes (the "closed" part).
  repo_split.py public-settings OWNER/NAME [--workflows DIR] [--apply] [--preimage FILE]
      plan (default) or apply the public repo baseline: PRs from collaborators only, issues and
      wiki off, default token read-only, actions limited to GitHub-owned plus the third-party
      owners used by DIR's workflows. --apply needs --preimage (current values are saved first).

Nothing here creates a repository, a deploy key or a secret: those are publication and new
credentials, done only after the owner's "yes" for that repo (see SKILL.md).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parent
PINNED = ("export.sh", "guard-pr.sh")
WORKFLOWS = ("public-preview.yml", "public-export.yml")
DEFAULT_GITLEAKS = "/usr/local/lib/gitleaks-8.30.1"
SETTINGS_TRIES = 4  # PATCH, pause, read back; on 14.12 a second PATCH was needed
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PREFIX_RE = re.compile(r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$")
LABEL_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
GITLEAKS_RE = re.compile(r"^/[A-Za-z0-9_./-]+$")
USES_RE = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)", re.M)

DENY_SKELETON = """\
# repo-split private markers (ERE, one per line). Never published: lives outside the prefix.
# List this repo's host addresses, internal host names, database and service names.
# export.sh refuses to run while this file has no pattern.
"""


def fail(msg: str) -> "None":
    print(f"repo-split: {msg}", file=sys.stderr)
    sys.exit(2)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def render(name: str, key_label: str, wait_label: str, gitleaks: str) -> str:
    text = (SRC / "templates" / "private" / name).read_text()
    return (text.replace("__KEY_LABEL__", key_label).replace("__WAIT_LABEL__", wait_label)
            .replace("__GITLEAKS_BIN__", gitleaks))


def no_links(repo: Path, path: Path) -> None:
    """Refuse a target outside the repository: any symlink on the way, or the target itself
    (a dangling link too), would make the write land somewhere else."""
    rel = path.relative_to(repo)
    cur = repo
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            fail(f"{cur} is a symbolic link; nothing was changed")


def write_new(path: Path, text: str, mode: int | None = None) -> str:
    """Write unless a different file is already there; identical content counts as done."""
    if path.exists():
        if path.read_text() == text:
            return f"same    {path}"
        fail(f"{path} exists with other content; compare and merge by hand, nothing was changed")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if mode is not None:
        path.chmod(mode)
    return f"wrote   {path}"


def cmd_install(a: argparse.Namespace) -> int:
    repo = Path(a.repo).resolve()
    if not (repo / ".git").exists():
        fail(f"{repo} is not a git repository root")
    wait_label = a.wait_label or a.key_label
    for value, rx, what in ((a.public, NAME_RE, "--public"), (a.prefix, PREFIX_RE, "--prefix"),
                            (a.key_label, LABEL_RE, "--key-label"),
                            (wait_label, LABEL_RE, "--wait-label"), (a.gitleaks_bin, GITLEAKS_RE, "--gitleaks-bin")):
        if not rx.match(value):
            fail(f"bad {what}: {value!r}")
    # Check every target before writing anything, so a refusal leaves the repo untouched.
    plan: list[tuple[Path, str, int | None]] = []
    for f in PINNED:
        plan.append((repo / "tools" / "repo-split" / f, (SRC / f).read_text(), 0o755))
    for wf in WORKFLOWS:
        plan.append((repo / ".github" / "workflows" / wf, render(wf, a.key_label, wait_label, a.gitleaks_bin), None))
    plan.append((repo / ".github" / "repo-split.conf", f"PUBLIC_REPO={a.public}\nPREFIX={a.prefix}\n", None))
    deny = repo / ".github" / "repo-split.deny"
    gate = repo / ".github" / "merge-gate.toml"
    for path in [p for p, _, _ in plan] + [deny, gate]:
        no_links(repo, path)
    for path, text, _ in plan:
        if path.exists() and path.read_text() != text:
            fail(f"{path} exists with other content; compare and merge by hand, nothing was changed")
    out = [write_new(p, t, m) for p, t, m in plan]
    if not deny.exists():
        out.append(write_new(deny, DENY_SKELETON))
    if gate.exists():
        out.append(f"kept    {gate} (add export-guard and public-ci to required by hand if missing)")
    else:
        out.append(write_new(gate, 'required = ["export-guard", "public-ci"]\n'))
    print("\n".join(out))
    return 0


def cmd_status(a: argparse.Namespace) -> int:
    repo = Path(a.repo).resolve()
    drift = []
    for f in PINNED:
        p = repo / "tools" / "repo-split" / f
        if not p.exists():
            drift.append(f"missing {p}")
        elif sha(p) != sha(SRC / f):
            drift.append(f"drift   {p}")
    for line in drift:
        print(line)
    if not drift:
        print("ok      pinned copy matches the source")
    return 1 if drift else 0


def tracked(repo: Path) -> list[tuple[str, int]]:
    raw = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "--cached"],
                         check=True, capture_output=True).stdout
    out = []
    for name in raw.decode("utf-8", "surrogateescape").split("\0"):
        if not name:
            continue
        p = repo / name
        out.append((name, p.stat().st_size if p.is_file() and not p.is_symlink() else 0))
    return out


def cmd_measure(a: argparse.Namespace) -> int:
    repo = Path(a.repo).resolve()
    if not PREFIX_RE.match(a.prefix):
        fail(f"bad --prefix: {a.prefix!r}")
    files = tracked(repo)
    if not files:
        fail("no tracked files")
    inside = [f for f in files if f[0].startswith(a.prefix.rstrip("/") + "/")]
    n_all, n_pub = len(files), len(inside)
    b_all, b_pub = sum(s for _, s in files), sum(s for _, s in inside)
    report = {
        "files_total": n_all, "files_closed": n_all - n_pub,
        "closed_share_files": round((n_all - n_pub) / n_all * 100, 1),
        "bytes_total": b_all, "bytes_closed": b_all - b_pub,
        "closed_share_bytes": round((b_all - b_pub) / b_all * 100, 1) if b_all else 0.0,
    }
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


def third_party_owners(workflows: Path) -> list[str]:
    owners = set()
    for f in sorted(workflows.glob("*.y*ml")):
        for ref in USES_RE.findall(f.read_text()):
            if ref.startswith(("./", "docker://")):
                continue
            owner_repo = ref.split("@", 1)[0]
            owner = owner_repo.split("/", 1)[0]
            if owner not in ("actions", "github"):
                owners.add("/".join(owner_repo.split("/")[:2]) + "@*")
    return sorted(owners)


def gh(*args: str, data: dict | None = None) -> str:
    cmd = ["gh", "api", *args]
    if data is not None:
        cmd += ["--input", "-"]
    r = subprocess.run(cmd, input=json.dumps(data) if data is not None else None,
                       capture_output=True, text=True)
    if r.returncode != 0:
        fail(f"gh api {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def cmd_public_settings(a: argparse.Namespace) -> int:
    if not NAME_RE.match(a.repo):
        fail(f"bad repository name {a.repo!r}")
    patterns = third_party_owners(Path(a.workflows)) if a.workflows else []
    plan = {
        "repo": {"has_issues": False, "has_wiki": False, "pull_request_creation_policy": "collaborators_only"},
        "actions/permissions": {"enabled": True, "allowed_actions": "selected"},
        "actions/permissions/selected-actions": {"github_owned_allowed": True, "verified_allowed": False,
                                                 "patterns_allowed": patterns},
        "actions/permissions/workflow": {"default_workflow_permissions": "read",
                                         "can_approve_pull_request_reviews": False},
    }
    print(json.dumps(plan, ensure_ascii=False, indent=1))
    if not a.apply:
        print("plan only; rerun with --apply --preimage FILE to apply", file=sys.stderr)
        return 0
    if not a.preimage:
        fail("--apply needs --preimage FILE")
    base = f"repos/{a.repo}"
    pre = {
        "repo": json.loads(gh(base)),
        "actions/permissions": json.loads(gh(f"{base}/actions/permissions")),
        "actions/permissions/workflow": json.loads(gh(f"{base}/actions/permissions/workflow")),
    }
    # The current allow list exists only while allowed_actions is "selected"; keep it so the PUT
    # below can be undone.
    if pre["actions/permissions"].get("allowed_actions") == "selected":
        pre["actions/permissions/selected-actions"] = json.loads(gh(f"{base}/actions/permissions/selected-actions"))
    try:  # never overwrite an earlier preimage: it may be the only copy of the first state
        with open(a.preimage, "x", encoding="utf-8") as f:
            f.write(json.dumps(pre, ensure_ascii=False, indent=1))
    except FileExistsError:
        fail(f"{a.preimage} exists; give a new preimage file, nothing was changed")
    gh("-X", "PUT", f"{base}/actions/permissions", data=plan["actions/permissions"])
    gh("-X", "PUT", f"{base}/actions/permissions/selected-actions", data=plan["actions/permissions/selected-actions"])
    gh("-X", "PUT", f"{base}/actions/permissions/workflow", data=plan["actions/permissions/workflow"])
    # On a new repository GitHub can accept the PATCH and later show the old
    # pull_request_creation_policy (seen 14.12 on two fresh repositories). Send it again after a
    # pause until the read back holds, and read back every other setting too.
    settle = float(os.environ.get("REPO_SPLIT_SETTLE_S", "5"))
    for attempt in range(SETTINGS_TRIES):
        gh("-X", "PATCH", base, data=plan["repo"])
        time.sleep(settle)
        bad = differs(plan, base)
        if not bad:
            break
        print(f"read back differs (attempt {attempt + 1} of {SETTINGS_TRIES}): {bad}", file=sys.stderr)
    else:
        fail(f"read back still differs after {SETTINGS_TRIES} attempts: {bad}; "
             "run public-settings again after the first push, with a new preimage file")
    print(f"applied; preimage in {a.preimage}")
    return 0


def differs(plan: dict, base: str) -> dict:
    """Settings whose read back is not what the plan set: {"path.key": value read}."""
    bad = {}
    for path, want in plan.items():
        got = json.loads(gh(base if path == "repo" else f"{base}/{path}"))
        for key, value in want.items():
            seen = got.get(key)
            if isinstance(value, list) and isinstance(seen, list):
                seen_cmp, value = sorted(seen), sorted(value)
            else:
                seen_cmp = seen
            # type too: 0 == False and 1 == True in Python, a number must not pass for a flag
            if type(seen_cmp) is not type(value) or seen_cmp != value:
                bad[f"{path}.{key}"] = seen
    return bad


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="repo_split.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("install")
    i.add_argument("repo")
    i.add_argument("--public", required=True)
    i.add_argument("--prefix", required=True)
    i.add_argument("--key-label", required=True)
    i.add_argument("--wait-label", help="runners that only wait for the public run (default: the key "
                                        "label, where one waiting PR holds back the others)")
    i.add_argument("--gitleaks-bin", default=DEFAULT_GITLEAKS)
    s = sub.add_parser("status")
    s.add_argument("repo")
    m = sub.add_parser("measure")
    m.add_argument("repo")
    m.add_argument("--prefix", required=True)
    ps = sub.add_parser("public-settings")
    ps.add_argument("repo")
    ps.add_argument("--workflows")
    ps.add_argument("--apply", action="store_true")
    ps.add_argument("--preimage")
    a = p.parse_args(argv)
    return {"install": cmd_install, "status": cmd_status, "measure": cmd_measure,
            "public-settings": cmd_public_settings}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
