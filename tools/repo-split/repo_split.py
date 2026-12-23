#!/usr/bin/env python3
"""repo-split: one private repo + one public repo, linked by a guarded export (canon:
public-private-split). Single source of the mechanics; projects carry a pinned copy.

  repo_split.py install <private-repo> --public OWNER/NAME --prefix DIR --key-label LABEL
                        --scheme snapshot|subtree [--include PATH[:PUBLIC] ...]
                        [--wait-label LABEL] [--gitleaks-bin PATH] [--max-closed-pct N]
      copy export.sh and guard-pr.sh into <repo>/tools/repo-split/, render the private workflows,
      write .github/repo-split.conf, a .github/repo-split.deny skeleton (never overwritten) and
      .github/merge-gate.toml. Refuses to overwrite a different existing workflow or conf.
      snapshot publishes only the current files named by --include (at least one; --prefix . means
      the repository root) and also installs split_drift_guard.py, audit.py and a
      .github/repo-split.decisions skeleton (never overwritten).
      subtree publishes the whole history of the prefix, deleted files included, so it is refused
      for a prefix that already has history.
  repo_split.py status <private-repo>
      pinned copy vs this source: ok, or which files drifted (exit 1). A conf without SCHEME is
      a problem too: export.sh would read it as subtree.
  repo_split.py measure <repo> --prefix DIR
      share of the tracked tree outside the prefix, by files and bytes (the "closed" part).
  repo_split.py public-settings OWNER/NAME [--workflows DIR] [--no-main-rule] [--apply] [--preimage FILE]
      plan (default) or apply the public repo baseline: PRs from collaborators only, issues and
      wiki off, default token read-only, actions limited to GitHub-owned plus the third-party
      owners used by DIR's workflows, and a ruleset that lets only a deploy key write the default
      branch. --apply needs --preimage (current values are saved first). An export that pushes over
      HTTPS under a user account stops working once the ruleset is on: move it to the deploy key
      first, or pass --no-main-rule.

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
ROOT = SRC.parents[1]
PINNED = ("tools/repo-split/export.sh", "tools/repo-split/guard-pr.sh")
# Private markers and decisions name what must stay hidden: never public, whatever the lists say.
CONTROL = (".github/repo-split.conf", ".github/repo-split.deny", ".github/repo-split.decisions")
SNAPSHOT_PINNED = ("tools/repo-split/audit.py", ".github/checks/split_drift_guard.py")
WORKFLOWS = ("public-preview.yml", "public-export.yml")
DEFAULT_GITLEAKS = "/usr/local/lib/gitleaks-8.30.1"
SETTINGS_TRIES = 4  # PATCH, pause, read back; on 14.12 a second PATCH was needed
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PREFIX_RE = re.compile(r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$")
LABEL_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
GITLEAKS_RE = re.compile(r"^/[A-Za-z0-9_./-]+$")
USES_RE = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)", re.M)

MAIN_RULE = {
    "name": "main: export only", "target": "branch", "enforcement": "active",
    "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
    "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}, {"type": "update"}],
    "bypass_actors": [{"actor_id": None, "actor_type": "DeployKey", "bypass_mode": "always"}],
}

DENY_SKELETON = """\
# repo-split private markers (ERE, one per line). Never published: lives outside the prefix.
# List this repo's host addresses, internal host names, database and service names.
# export.sh refuses to run while this file has no pattern.
"""


DECISIONS_SKELETON = """\
# repo-split decisions, tab separated: every tracked file is either in INCLUDE= of
# .github/repo-split.conf (public) or under a line here:  private<TAB>path or dir/<TAB>reason
"""


def fail(msg: str) -> "None":
    print(f"repo-split: {msg}", file=sys.stderr)
    sys.exit(2)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def render(name: str, key_label: str, wait_label: str, gitleaks: str, max_closed: int = 10) -> str:
    text = (SRC / "templates" / "private" / name).read_bytes().decode()
    return (text.replace("__KEY_LABEL__", key_label).replace("__WAIT_LABEL__", wait_label)
            .replace("__GITLEAKS_BIN__", gitleaks).replace("__MAX_CLOSED_PCT__", str(max_closed)))


def plain(path: str) -> bool:
    """A relative path as export.sh takes it: plain names, no ., .. or .git part (git refuses
    to track .git in any letter case, so the export would fail later)."""
    return bool(PREFIX_RE.fullmatch(path)) and not {".", "..", ".git"} & set(path.lower().split("/"))


def covered(path: str, opened: list[str]) -> bool:
    return any(path == o or path.startswith(o + "/") for o in opened)


def has_history(repo: Path, prefix: str) -> bool:
    # As export.sh reads it: a local replace ref or graft must not hide real commits.
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.devnull}
    shallow = subprocess.run(["git", "-C", str(repo), "rev-parse", "--is-shallow-repository"],
                             capture_output=True, text=True, env=env)
    if shallow.returncode != 0 or shallow.stdout.strip() != "false":
        fail("cannot see the whole history (shallow clone or git error); nothing was changed")
    # --full-history: without it git skips a side of a merge that left the prefix unchanged
    r = subprocess.run(["git", "-C", str(repo), "log", "--all", "--full-history", "-n", "1", "--format=%H",
                        "--", prefix],
                       capture_output=True, text=True, env=env)
    if r.returncode != 0:
        fail(f"cannot read the history of {prefix}: {r.stderr.strip()}; nothing was changed")
    return bool(r.stdout.strip())


def decisions_skeleton(opened: list[str], files: list[str]) -> str:
    """The split's own files are private unless an INCLUDE already opens them."""
    return DECISIONS_SKELETON + "".join(
        f"private\t{f}\trepo-split mechanics\n" for f in files
        if not covered(f, opened))


def no_links(repo: Path, path: Path) -> None:
    """Refuse a target outside the repository: any symlink on the way, or the target itself
    (a dangling link too), would make the write land somewhere else. Refuse a file where a
    directory is needed and the other way round: the write would stop halfway."""
    rel = path.relative_to(repo)
    cur = repo
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            fail(f"{cur} is a symbolic link; nothing was changed")
        if cur.exists() and not (cur.is_file() if cur == path else cur.is_dir()):
            fail(f"{cur} is not a {'file' if cur == path else 'directory'}; nothing was changed")


def write_new(path: Path, text: str, mode: int | None, made: list[Path]) -> str:
    """Write unless a different file is already there; identical content counts as done.
    Everything it creates goes to `made` first, so that a failure can be undone."""
    if path.exists():
        if path.read_bytes() == text.encode():
            return f"same    {path}"
        fail(f"{path} exists with other content; compare and merge by hand, nothing was changed")
    for d in reversed([d for d in path.parents if not d.exists()]):
        d.mkdir()
        made.append(d)
    with path.open("x") as f:  # x: a file that appeared meanwhile is not ours to overwrite or undo
        made.append(path)
        f.write(text)
    if mode is not None:
        path.chmod(mode)
    return f"wrote   {path}"


def cmd_install(a: argparse.Namespace) -> int:
    repo = Path(a.repo).resolve()
    if not (repo / ".git").exists():
        fail(f"{repo} is not a git repository root")
    wait_label = a.wait_label or a.key_label
    for value, rx, what in ((a.public, NAME_RE, "--public"), (a.key_label, LABEL_RE, "--key-label"),
                            (wait_label, LABEL_RE, "--wait-label"), (a.gitleaks_bin, GITLEAKS_RE, "--gitleaks-bin")):
        if not rx.fullmatch(value):
            fail(f"bad {what}: {value!r}")
    snapshot = a.scheme == "snapshot"
    if not (plain(a.prefix) or (snapshot and a.prefix == ".")):
        fail(f"bad --prefix: {a.prefix!r}")
    if not 0 <= a.max_closed_pct <= 100:
        fail(f"bad --max-closed-pct: {a.max_closed_pct}")
    if snapshot and not a.include:
        fail("--scheme snapshot needs at least one --include PATH[:PUBLIC]")
    if not snapshot and a.include:
        fail("--include belongs to --scheme snapshot")
    for inc in a.include:
        if inc.count(":") > 1 or not all(plain(x) for x in inc.split(":")):
            fail(f"bad --include: {inc!r}")
    base = "" if a.prefix == "." else a.prefix + "/"  # INCLUDE paths are relative to the prefix
    opened = [base + inc.split(":", 1)[0] for inc in a.include] if snapshot else [a.prefix]
    shown = [f for f in CONTROL if covered(f, opened)]
    if shown:
        fail(f"{', '.join(shown)} would become public; choose narrower paths")
    conf_text = f"PUBLIC_REPO={a.public}\nSCHEME={a.scheme}\nPREFIX={a.prefix}\n" + "".join(
        f"INCLUDE={inc}\n" for inc in a.include)
    # Check every target before writing anything, so a refusal leaves the repo untouched.
    plan: list[tuple[Path, str, int | None]] = []
    for f in PINNED + (SNAPSHOT_PINNED if snapshot else ()):
        plan.append((repo / f, (ROOT / f).read_bytes().decode(), 0o755 if f.endswith(".sh") else None))
    for wf in WORKFLOWS:
        plan.append((repo / ".github" / "workflows" / wf, render(wf, a.key_label, wait_label, a.gitleaks_bin,
                                                                       a.max_closed_pct), None))
    conf = repo / ".github" / "repo-split.conf"
    plan.append((conf, conf_text, None))
    deny = repo / ".github" / "repo-split.deny"
    gate = repo / ".github" / "merge-gate.toml"
    decisions = repo / ".github" / "repo-split.decisions"
    for path in [p for p, _, _ in plan] + [deny, gate, decisions]:
        no_links(repo, path)
    for path, text, _ in plan:
        if path.exists() and path.read_bytes() != text.encode():
            fail(f"{path} exists with other content; compare and merge by hand, nothing was changed")
    # The same conf already in place means the split is running; its prefix has history by now.
    if not snapshot and not conf.exists() and has_history(repo, a.prefix):
        fail(f"{a.prefix}/ already has history, and subtree would publish all of it, deleted files "
             "included. Use --scheme snapshot; nothing was changed")
    if not deny.exists():
        plan.append((deny, DENY_SKELETON, None))
    if snapshot and not decisions.exists():
        own = dict.fromkeys(str(p.relative_to(repo)) for p in [*(p for p, _, _ in plan), deny, gate, decisions])
        plan.append((decisions, decisions_skeleton(opened, list(own)), None))
    kept = gate.exists()
    if not kept:
        plan.append((gate, 'required = ["export-guard", "public-ci"]\n', None))
    made: list[Path] = []
    try:
        out = [write_new(p, t, m, made) for p, t, m in plan]
    except BaseException as e:  # no rights, a full disk, Ctrl-C: remove what this run created
        left = []
        for p in reversed(made):
            try:
                p.rmdir() if p.is_dir() else p.unlink()
            except OSError:
                left.append(str(p))
        if not isinstance(e, (OSError, SystemExit)):
            raise
        fail(f"cannot write: {e}; " + (f"could not remove {', '.join(left)}" if left else "nothing was changed"))
    if kept:
        out.append(f"kept    {gate} (add export-guard and public-ci to required by hand if missing)")
    print("\n".join(out))
    return 0


def cmd_status(a: argparse.Namespace) -> int:
    repo = Path(a.repo).resolve()
    drift = []
    conf = repo / ".github" / "repo-split.conf"
    lines = conf.read_bytes().decode().split("\n") if conf.exists() else []  # LF only, as sed in export.sh
    schemes = [x.removeprefix("SCHEME=") for x in lines if x.startswith("SCHEME=")]
    if not schemes or schemes[-1] not in ("snapshot", "subtree"):
        drift.append(f"no valid SCHEME in {conf} (export.sh would take subtree and publish history)")
    for f in PINNED + (SNAPSHOT_PINNED if schemes[-1:] == ["snapshot"] else ()):
        p = repo / f
        if not p.exists():
            drift.append(f"missing {p}")
        elif sha(p) != sha(ROOT / f):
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
    if not a.no_main_rule:
        plan["ruleset"] = MAIN_RULE
    print(json.dumps(plan, ensure_ascii=False, indent=1))
    if not a.apply:
        print("plan only; rerun with --apply --preimage FILE to apply", file=sys.stderr)
        return 0
    if not a.preimage:
        fail("--apply needs --preimage FILE")
    base = f"repos/{a.repo}"
    rulesets = []
    if not a.no_main_rule:
        keys = json.loads(gh(f"{base}/keys?per_page=100"))
        if not any(k.get("read_only") is False for k in keys):
            fail(f"{a.repo} has no deploy key with write access: the main rule would stop every export; "
                 "add the key first or pass --no-main-rule; nothing was changed")
        # full bodies: the list shows only names and ids
        rulesets = [json.loads(gh(f"{base}/rulesets/{x['id']}"))
                    for x in json.loads(gh(f"{base}/rulesets?per_page=100"))]
    pre = {
        "repo": json.loads(gh(base)),
        "actions/permissions": json.loads(gh(f"{base}/actions/permissions")),
        "actions/permissions/workflow": json.loads(gh(f"{base}/actions/permissions/workflow")),
    }
    # The current allow list exists only while allowed_actions is "selected"; keep it so the PUT
    # below can be undone.
    if pre["actions/permissions"].get("allowed_actions") == "selected":
        pre["actions/permissions/selected-actions"] = json.loads(gh(f"{base}/actions/permissions/selected-actions"))
    if not a.no_main_rule:
        pre["rulesets"] = rulesets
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
    if not a.no_main_rule:
        old = [x["id"] for x in rulesets if x["name"] == MAIN_RULE["name"]]
        how = ("PUT", f"{base}/rulesets/{old[0]}") if old else ("POST", f"{base}/rulesets")
        new_id = json.loads(gh("-X", *how, data=MAIN_RULE))["id"]
        got = json.loads(gh(f"{base}/rulesets/{new_id}"))
        bad = {k: got.get(k) for k, want in MAIN_RULE.items() if not same_rule(k, got.get(k), want)}
        if bad:
            fail(f"ruleset {new_id} reads back differently: {bad}")
    print(f"applied; preimage in {a.preimage}")
    return 0


def same_rule(key: str, got, want) -> bool:
    if key == "rules":  # GitHub may add default parameters to a rule; the set of rules must match
        return sorted(x["type"] for x in got or []) == sorted(x["type"] for x in want)
    return got == want


def differs(plan: dict, base: str) -> dict:
    """Settings whose read back is not what the plan set: {"path.key": value read}."""
    bad = {}
    for path, want in plan.items():
        if path == "ruleset":
            continue  # written last and read back on its own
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
    # GIT_DIR and the like win over `git -C`: a check would read another repository than the one written.
    for k in [k for k in os.environ if k.startswith("GIT_")]:
        del os.environ[k]
    p = argparse.ArgumentParser(prog="repo_split.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("install")
    i.add_argument("repo")
    i.add_argument("--public", required=True)
    i.add_argument("--prefix", required=True)
    i.add_argument("--scheme", required=True, choices=("snapshot", "subtree"))
    i.add_argument("--include", action="append", default=[], metavar="PATH[:PUBLIC]")
    i.add_argument("--max-closed-pct", type=int, default=10)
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
    ps.add_argument("--no-main-rule", action="store_true")
    ps.add_argument("--apply", action="store_true")
    ps.add_argument("--preimage")
    a = p.parse_args(argv)
    return {"install": cmd_install, "status": cmd_status, "measure": cmd_measure,
            "public-settings": cmd_public_settings}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
