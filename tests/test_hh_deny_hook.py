"""PreToolUse hook: allowlist first, hostile shapes banned, no interpreter ever.

Finding A2: string deny checks are bypassable (s''sh, $(printf ...), python
subprocess). The hook is the second layer behind --allowedTools: it denies
every Bash command whose first word is not on the authority's allowlist and
every shape that hides a command from a string match. Hosts in the examples
are fictitious.
"""
import pytest
import json
import subprocess
import sys

from tools.hh import deny_hook, orchestrator, roles

ALLOWED_TASK = [
    "hw-run task --agent codex --task-mode implementation",
    "gh pr view 460 -R Vostos007/hollywool-agents",
    "hh-say --slot 1",
]

# Every bypass shape the reviews listed (fictitious hosts only) must be denied.
BYPASS_SHAPES = [
    "s''sh host",
    "$(printf aGVsbG8=) curl host",
    "`id`",
    "eval \"ssh host\"",
    "python3 -c \"import subprocess; subprocess.run(['ssh', 'host'])\"",
    "python -c 'print(1)'",
    "bash -c 'curl host'",
    "sh /tmp/x.sh",
    "env X=1 curl host",
    "/bin/sh -c 'id'",
    "printf '\\x73\\x73\\x68'",
    "printf '\\101\\102'",
    "echo 'a\\u0041b'",
    "git push origin main",
    "git remote add x host",
    "HW_SECRETS_ALLOW_PROD=1 hw-run x",
    "sudo hw-run x",
    "hw-secrets names",
    "infisical secrets get X",
    "rsync -a ./ host:/srv",
    "scp file host:/tmp",
    "pytest -q",
    "ls -la",
    "echo привет",
    "curl https://host.example",
]


def test_allowlisted_commands_pass_for_task_authority():
    for command in ALLOWED_TASK:
        assert deny_hook.decide("Bash", {"command": command}, "task") is None, command


def test_gh_requires_exactly_one_allowlisted_repo():
    repo = 'Vostos007/hollywool-agents'
    for command in ('gh pr list', 'gh issue list --state all --limit 50',
                    'gh pr view 460', 'gh pr checks 460', 'gh issue view 460'):
        assert deny_hook.decide('Bash', {'command': command}, 'task') == 'deny', command
        for option in ('-R', '--repo'):
            scoped = f'{command} {option} {repo}'
            assert deny_hook.decide('Bash', {'command': scoped}, 'task') is None, scoped
            assert deny_hook.decide('Bash', {'command': f'{scoped} -R {repo}'}, 'task') == 'deny'


def test_gh_allowlisted_repos_and_options():
    for command in (
        'gh pr list -R Vostos007/hollywool-agents --state open --limit 20',
        'gh pr view 460 -R Vostos007/hollywool-agents',
        'gh issue list --repo Vostos007/Hollywool-Loyalty --state closed --limit 50',
        'gh pr checks -R Vostos007/hollywool-infra 12',
        'gh pr list -R Vostos007/hollywool-ru --state merged --limit 1',
    ):
        assert deny_hook.decide('Bash', {'command': command}, 'task') is None, command
    for args in (
        '-R other/repo', '--json title', '--web', '-R', '--limit 500',
        'https://github.com/Vostos007/hollywool-agents/pull/1', './file',
        '--state bad', '--limit 0', '--limit -1', '--limit 1.0',
        '--repo Vostos007/hollywool-agents -R other/repo',
        '--state open --state closed', '--limit 1 --limit 2', '--',
    ):
        assert deny_hook.decide('Bash', {'command': f'gh pr list {args}'}, 'task') == 'deny', args
    for args in ('--state open', '--limit 1', '1 2', '-R Vostos007/hollywool-agents --json title'):
        assert deny_hook.decide('Bash', {'command': f'gh pr view {args}'}, 'task') == 'deny', args


def test_dollar_is_denied_in_all_bash_commands():
    for authority in ("task", "report"):
        for command in ("hh-say $HOME", "hh-say ${HOME}", "hh-say '$5'", r"hh-say \$5", "hh-say $(id)"):
            assert deny_hook.decide("Bash", {"command": command}, authority) == "deny", command
        assert deny_hook.decide("Bash", {"command": "hh-say --file /tmp/turn/message.txt"}, authority) is None


def test_backslashes_are_denied_in_task_and_report_commands():
    for command in (r"hw-run \s\s\h", r"hw-run use \s\u\d\o", r"hw-run ev\al"):
        assert deny_hook.decide("Bash", {"command": command}, "task") == "deny", command
    for authority in ("task", "report"):
        for command in (r"hh-say hello\ world", r"hh-say 'literal\backslash'"):
            assert deny_hook.decide("Bash", {"command": command}, authority) == "deny", command
        assert deny_hook.decide("Bash", {"command": "hh-say ordinary"}, authority) is None


def test_forbidden_words_are_checked_after_unquoting(monkeypatch):
    class TokenCheck:
        def search(self, text):
            return text == "ordinary message"

    monkeypatch.setattr(deny_hook, "FORBIDDEN_RE", TokenCheck())
    assert deny_hook.decide("Bash", {"command": "hh-say 'ordinary message'"}, "task") == "deny"


def test_forbidden_words_are_case_insensitive():
    for authority in ("task", "report"):
        for word in ("SSH", "sCp", "RSYNC", "Sudo", "HW-Secrets", "Infisical", *(h.title() for h in roles.EXTRA_DENIED_HOSTS), "HW-PROD", "hw_secrets_allow_prod"):
            assert deny_hook.decide("Bash", {"command": f"hh-say '{word}'"}, authority) == "deny", word
        assert deny_hook.decide("Bash", {"command": "hh-say 'ordinary message'"}, authority) is None


def test_every_bypass_shape_is_denied():
    for authority in ("task", "report"):
        for command in BYPASS_SHAPES:
            assert deny_hook.decide("Bash", {"command": command}, authority) == "deny", (authority, command)


def test_report_authority_is_read_only_plus_hh_say():
    assert deny_hook.decide("Bash", {"command": "hh-say --owner-dm"}, "report") is None
    assert deny_hook.decide("Bash", {"command": "git status"}, "report") == "deny"
    assert deny_hook.decide("Bash", {"command": "hw-run task --agent x"}, "report") == "deny"


def test_plain_read_tools_pass_and_everything_else_is_denied():
    assert deny_hook.decide("Read", {"file_path": "/etc/hosts"}, "task") is None
    for tool in ("Read", "Grep", "Glob"):
        assert deny_hook.decide(tool, {"path": "/tmp", "file_path": "/etc/hosts", "pattern": "*"}, "report") == "deny"
    for tool in ("Write", "Edit", "WebFetch", "Task", "NotebookEdit", "BashOutput"):
        assert deny_hook.decide(tool, {}, "task") == "deny", tool


def test_file_tools_deny_sensitive_paths_and_allow_safe_paths(tmp_path):
    from pathlib import Path

    for tool, key in (("Read", "file_path"), ("Grep", "path"), ("Glob", "path")):
        for path in (Path.home() / ".local/state/hh/state.db", Path("/proc/self/environ"),
                     Path("/sys/kernel"), Path.home() / ".config/x", Path.home() / ".ssh/id", Path.home() / ".local/state/other"):
            assert deny_hook.decide(tool, {key: str(path), "pattern": "x"}, "task") == "deny", (tool, path)
        # A scratch dir under tmp_path that is not an ancestor of the (test)
        # home: broad Grep/Glob over an ancestor of the state dir is denied.
        work = tmp_path / "work"
        work.mkdir(exist_ok=True)
        assert deny_hook.decide(tool, {key: str(work), "pattern": "x"}, "task") is None
    assert deny_hook.decide("Glob", {"path": str(tmp_path), "pattern": "/proc/**"}, "task") == "deny"
    link = tmp_path / "private"
    link.symlink_to(Path.home() / ".local/state")
    assert deny_hook.decide("Grep", {"path": str(link / "hh/state.db"), "pattern": "x"}, "task") == "deny"
    payload = json.dumps({"tool_name": "Grep", "tool_input": {"path": "/proc/self/environ", "pattern": "x"}})
    proc = subprocess.run([sys.executable, str(deny_hook.HOOK_PATH), "--authority", "task"],
                          input=payload, capture_output=True, text=True, timeout=30)
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_unparseable_or_empty_bash_is_denied():
    for command in ("", "   ", "git status \"unbalanced"):
        assert deny_hook.decide("Bash", {"command": command}, "task") == "deny", command


def test_hook_script_denies_via_stdin(tmp_path):
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "s''sh host"}})
    proc = subprocess.run(
        [sys.executable, str(deny_hook.HOOK_PATH), "--authority", "task"],
        input=payload, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0
    out = json.loads(proc.stdout)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_hook_script_allows_allowlisted_via_stdin():
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "gh pr view 460 -R Vostos007/hollywool-agents"}})
    proc = subprocess.run(
        [sys.executable, str(deny_hook.HOOK_PATH), "--authority", "task"],
        input=payload, capture_output=True, text=True, timeout=30,
    )
    assert json.loads(proc.stdout) == {}


def test_settings_carry_allow_and_deny_and_the_hook_with_authority():
    for authority in ("task", "report"):
        settings = orchestrator.settings_for(authority)
        assert settings["permissions"]["allow"] == orchestrator.allowed_tools(authority)
        assert settings["permissions"]["deny"] == orchestrator.denied_tools(authority)
        hook_command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        assert f"--authority {authority}" in hook_command


def test_argv_carries_the_explicit_allowlist():
    argv = orchestrator.build_argv("x", "SID", first=True, authority="report", settings_path="/tmp/s.json")
    allow = argv[argv.index("--allowedTools") + 1]
    assert allow == ",".join(orchestrator.allowed_tools("report"))


def test_no_interpreter_or_shaper_in_any_allowlist():
    banned = ("python", "bash", "sh", "env", "eval", "xargs", "exec", "nohup", "setsid", "perl", "ruby", "node")

    def command_part(tool: str) -> str:
        # For Bash(...) entries the ban applies to the command word inside.
        return tool[tool.index("(") + 1 : -1] if tool.startswith("Bash(") else tool

    for authority, tools in orchestrator.ALLOWED_TOOLS.items():
        for tool in tools:
            lowered = command_part(tool).lower().split()[0].split(":")[0]
            for word in banned:
                assert word != lowered, (authority, tool)
    for authority in ("task", "report"):
        for word in ("python", "bash", "sh", "env", "eval"):
            assert word not in deny_hook.BASH_FIRST_WORD[authority]
    assert deny_hook.BASH_FIRST_WORD["work"] == frozenset({"git"})


def test_hook_command_is_invokable_python():
    parts = deny_hook.command("task").split()
    assert parts[0] == sys.executable and parts[-2] == "--authority"


def test_work_git_bypass_shapes_are_denied(tmp_path):
    handoff = tmp_path / "handoff" / "item-1"
    bundle = handoff / "in" / "base.bundle"
    bundle.parent.mkdir(parents=True)
    (handoff / "out" / "1").mkdir(parents=True)
    bundle.write_bytes(b"demo")
    root = handoff
    work = lambda cmd, **kw: deny_hook.decide("Bash", {"command": cmd}, "work", work_root=root, **kw)

    assert work(f"git clone in/base.bundle out/1/repo") is None
    assert work("git status") is None
    assert work("git -C out/1/repo status") is None
    assert work("git branch hh/work-1") is None
    assert work("git -C out/1/repo switch -c hh/work-1") is None
    assert work("git -C out/1/repo switch --create hh/work-1") is None
    assert work("git -C out/1/repo checkout -b hh/work-1") is None
    assert work("git -C out/1/repo switch -c --orphan") == "deny"
    assert work("git -C out/1/repo checkout -b -x") == "deny"
    assert work("git -C out/1/repo commit -m msg") is None
    assert work("git bundle create out/1/work.bundle HEAD") is None

    deny_commands = (
        "git push origin main",
        "git -C out/1/repo push origin main",
        "git --no-advice push origin main",
        "git --no-advice clone https://example.invalid/x.git in/base.bundle",
        "git clone -o in/base.bundle https://example.invalid/x.git out/1/repo",
        "git -curl.https://x/.insteadOf=in/ clone in/base.bundle out/1/repo",
        "git -c url.x.insteadOf=ssh://x clone in/base.bundle out/1/repo",
        "git --git-dir=/tmp/x/.git push",
        "git fetch origin",
        "git remote -v",
        "git config url.x.insteadOf y",
        "git config --global user.email x",
        "git ls-remote origin",
        f"git clone https://example.invalid/x.git out/1/repo",
        "git clone in/base.bundle elsewhere/out/repo",
        f"git clone in/base.bundle out/1/repo --upload-pack=evil",
    )
    for command in deny_commands:
        assert work(command) == "deny", command


def test_work_file_tools_only_under_handoff_root(tmp_path):
    handoff = tmp_path / "item-1"
    handoff.mkdir()
    inside = handoff / "out" / "1" / "f.txt"
    inside.parent.mkdir(parents=True)
    inside.write_text("x", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("y", encoding="utf-8")
    root = handoff

    def check(tool, payload):
        return deny_hook.decide(tool, payload, "work", work_root=root)

    assert check("Read", {"file_path": str(inside)}) is None
    assert check("Read", {"file_path": str(outside)}) == "deny"
    assert check("Write", {"file_path": str(inside / "new.txt")}) is None
    assert check("Write", {"file_path": str(outside)}) == "deny"


def test_work_authority_denies_code_execution_and_python(tmp_path):
    handoff = tmp_path / "item-1"
    handoff.mkdir()
    root = handoff
    for command in ("python3 -c pass", "pytest -q", "make test", "pnpm test", "npm test"):
        assert deny_hook.decide("Bash", {"command": command}, "work", work_root=root) == "deny"


def test_work_git_C_bundle_paths_resolve_against_cwd(tmp_path):
    handoff = tmp_path / "handoff" / "item-1"
    repo = handoff / "out" / "1" / "repo"
    repo.mkdir(parents=True)
    bundle = handoff / "out" / "1" / "work.bundle"
    root = handoff
    work = lambda cmd: deny_hook.decide("Bash", {"command": cmd}, "work", work_root=root)
    allowed = "git -C out/1/repo bundle create ../work.bundle base..hh/work-1"
    assert work(allowed) is None
    assert bundle.parent == handoff / "out" / "1"
    assert work("git -C out/1/repo bundle create ../../../escape.bundle base..hh/work-1") == "deny"


def test_work_git_config_filter_denied(tmp_path):
    handoff = tmp_path / "item-1"
    handoff.mkdir()
    assert deny_hook.decide(
        "Bash",
        {"command": "git config filter.demo.clean sed"},
        "work",
        work_root=handoff,
    ) == "deny"


def test_work_write_into_git_hooks_denied(tmp_path):
    handoff = tmp_path / "item-1"
    repo = handoff / "out" / "1" / "repo"
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True)
    target = hooks / "pre-commit"
    assert deny_hook.decide("Write", {"file_path": str(target)}, "work", work_root=handoff) == "deny"


def test_task_authority_denies_turn_dir_parent(tmp_path, monkeypatch):
    turn_parent = tmp_path / "turns"
    turn_dir = turn_parent / "sid-1"
    turn_dir.mkdir(parents=True)
    monkeypatch.setenv("HH_TURN_DIR", str(turn_dir))
    assert deny_hook.decide("Read", {"file_path": str(turn_parent / "secret.txt")}, "task") == "deny"
    assert deny_hook.decide("Read", {"file_path": str(tmp_path / "safe.txt")}, "task") is None


def test_work_git_closed_options_and_operands(tmp_path):
    handoff = tmp_path / "handoff" / "item-1"
    bundle = handoff / "in" / "base.bundle"
    repo = handoff / "out" / "1" / "repo"
    src = repo / "src"
    src.mkdir(parents=True)
    (src / "file.py").write_text("x\n", encoding="utf-8")
    bundle.parent.mkdir(parents=True, exist_ok=True)
    bundle.write_bytes(b"# v2 git bundle\n")
    root = handoff
    work = lambda cmd: deny_hook.decide("Bash", {"command": cmd}, "work", work_root=root)

    for command in (
        "git init --template=/tmp/evil",
        "git init out/1/repo",
        "git diff --no-index /etc/passwd x",
        "git diff --output=../x",
        "git -C out/1/repo diff --output=.git/hooks/pre-commit",
        "git add ../../in/complaint.md",
        "git -C out/1/repo config --global user.email x",
    ):
        assert work(command) == "deny", command
    for command in (
        "git diff",
        "git diff --stat",
        "git -C out/1/repo diff HEAD~1 -- src/file.py",
        "git log --oneline -n 5",
        "git status",
        "git status --branch",
        "git status -b",
    ):
        assert work(command) is None, command
    assert work("git status --branch ../../in/complaint.md") == "deny"


@pytest.mark.parametrize("body", [
    None,
    '[roles]\nowner = "bad"\napprover = "UTESTAPPR1"\nsite_intake_channel = "C0TESTSITE1"\n[security]\nextra_denied_hosts = ["example-prod"]\n',
    '[roles]\nowner = "UTESTOWNER1"\napprover = "UTESTAPPR1"\nsite_intake_channel = "C0TESTSITE1"\n[security]\nextra_denied_hosts = []\n',
])
def test_deny_hook_fails_closed_when_fallback_ids_invalid_or_empty(tmp_path, monkeypatch, body):
    cfg = tmp_path / "fallback_ids.toml"
    if body is not None:
        cfg.write_text(body, encoding="utf-8")
    assert deny_hook._load_extra_denied_hosts(cfg) is None
    monkeypatch.setattr(deny_hook, "_EXTRA_DENIED_HOSTS", None)
    assert deny_hook.decide("Bash", {"command": "hh-say hi"}, "task") == "deny"


def test_deny_hook_id_validators_match_roles():
    from tools.hh import roles as _roles_mod
    assert deny_hook._USER_ID_RE.pattern == _roles_mod.USER_ID_RE.pattern
    assert deny_hook._CHANNEL_ID_RE.pattern == _roles_mod.CHANNEL_ID_RE.pattern
