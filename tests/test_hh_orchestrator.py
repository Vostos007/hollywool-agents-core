"""Orchestrator: one Claude session per (profile, MSK day), authority-scoped tools.

The claude binary itself is an external boundary; argv construction, tool
policy, settings and child environment are tested here.
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
from tools.hh import orchestrator


def test_claude_cli_preserves_stderr_for_failure_audit(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(orchestrator.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        returncode=1, stdout="not json", stderr="model unavailable"))
    result = orchestrator.ClaudeCli()(prompt="x", session_id="sid", first=True,
                                      authority="report", settings_path="settings", env={})
    assert result == (1, "not json", "model unavailable")


def test_session_id_is_stable_per_profile_and_day():
    # Given the same profile and the same MSK day
    sid = orchestrator.session_id("general", "2026-11-02")
    # Then the session id is a deterministic uuid5, different per profile and day
    assert sid == orchestrator.session_id("general", "2026-11-02")
    assert sid != orchestrator.session_id("loyalty-intake", "2026-11-02")
    assert sid != orchestrator.session_id("general", "2026-11-03")


def test_first_turn_uses_print_mode_with_explicit_session():
    argv = orchestrator.build_argv("вопрос", "SID", first=True, authority="report", settings_path="/tmp/s.json")
    assert argv[argv.index("-p") + 0 :][0] == "-p"
    assert argv[argv.index("--session-id") + 1] == "SID"
    assert "--resume" not in argv
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5"  # report turn, cheaper model
    assert argv[argv.index("--effort") + 1] == "medium"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--settings") + 1] == "/tmp/s.json"


def test_model_per_turn_kind():
    # Report (limited/read-only) turns run sonnet; task turns keep opus.
    report_argv = orchestrator.build_argv("x", "SID", first=True, authority="report", settings_path="/s.json")
    task_argv = orchestrator.build_argv("x", "SID", first=True, authority="task", settings_path="/s.json")
    assert report_argv[report_argv.index("--model") + 1] == "claude-sonnet-5-5"
    assert task_argv[task_argv.index("--model") + 1] == "claude-opus-5-5"
    assert report_argv[report_argv.index("--effort") + 1] == task_argv[task_argv.index("--effort") + 1] == "medium"
    assert orchestrator.model_for("report") == "claude-sonnet-5-5"
    assert orchestrator.model_for("task") == "claude-opus-5-5"


def test_wrapup_turn_runs_on_opus_despite_report_authority(tmp_path):
    # P3: the wrap-up passes authority="report" for its tool allowlist but must
    # stay on opus. The test drives the real wrap-up call path, so dropping the
    # explicit model= in wrapup.close_profile makes it fail.
    from tools.hh import store as store_mod, wrapup

    st = store_mod.Store(tmp_path / "state.db")
    st.begin_turn("general", "2026-11-02", "task")
    st.end_turn("general", "2026-11-02", authority="task")
    calls = []

    def claude(**kwargs):
        calls.append(kwargs)
        st.count_turn_post(kwargs["env"]["HH_TURN_ID"], summary=True)
        return 0, '{"result": "итог"}'

    audit = type("A", (), {"record": staticmethod(lambda *args, **kwargs: None)})()
    assert wrapup.close_profile(
        "general", store=st, claude=claude, owner_id=_HH_OWNER, state_dir=tmp_path,
        socket_path=str(tmp_path / "hh-say.sock"), day=lambda: "2026-11-02", audit=audit,
    ) == "closed"
    # The wrap-up turn itself pins the model; the argv then carries it.
    assert calls[0]["authority"] == "report"
    assert calls[0]["model"] == orchestrator.CLAUDE_MODEL == "claude-opus-5-5"
    argv = orchestrator.build_argv("итог", "SID", first=False, authority=calls[0]["authority"],
                                   settings_path="/s.json", model=calls[0]["model"])
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5"
    assert "--resume" in argv


def test_later_turns_resume_without_recreating_the_session():
    argv = orchestrator.build_argv("вопрос", "SID", first=False, authority="report", settings_path="/tmp/s.json")
    assert argv[argv.index("--resume") + 1] == "SID"
    assert "--session-id" not in argv


def test_child_uses_only_explicit_settings_and_no_user_mcp():
    for authority in ('task', 'report'):
        for first in (True, False):
            argv = orchestrator.build_argv('x', 'SID', first=first, authority=authority, settings_path='/tmp/s.json')
            assert '--strict-mcp-config' in argv
            assert '--mcp-config' not in argv
            assert argv[argv.index('--setting-sources') + 1] == ''


def test_no_bypass_flags_ever():
    for first in (True, False):
        argv = orchestrator.build_argv("x", "SID", first=first, authority="task", settings_path="/tmp/s.json")
        for flag in ("--dangerously-skip-permissions", "--yolo", "--dangerously"):
            assert flag not in argv


def test_always_denied_tools_present_for_every_authority():
    assert _hh_roles_mod.EXTRA_DENIED_HOSTS
    for authority in ("task", "report"):
        argv = orchestrator.build_argv("x", "SID", first=True, authority=authority, settings_path="/tmp/s.json")
        denied = argv[argv.index("--disallowedTools") + 1]
        for name in ("ssh", "scp", "rsync", *_hh_roles_mod.EXTRA_DENIED_HOSTS, "hw-secrets", "infisical", "sudo", "Bash(sudo:*)", "Bash(ssh:*)", "Bash(HW_SECRETS_ALLOW_PROD=*)"):
            assert name in denied


def test_report_authority_is_read_only():
    task_argv = orchestrator.build_argv("x", "SID", first=True, authority="task", settings_path="/s.json")
    report_argv = orchestrator.build_argv("x", "SID", first=True, authority="report", settings_path="/s.json")
    report_denied = report_argv[report_argv.index("--disallowedTools") + 1]
    for name in ("Edit", "Write", "NotebookEdit"):
        assert name in report_denied.split(",")
    assert "Bash" not in report_denied.split(",")
    task_denied = task_argv[task_argv.index("--disallowedTools") + 1]
    assert "Edit" not in task_denied.split(",")


def test_settings_registers_deny_hook_allow_and_deny():
    settings = orchestrator.settings_for("report")
    hook = settings["hooks"]["PreToolUse"][0]["hooks"][0]
    assert hook["command"].endswith("deny_hook.py --authority report")
    # Allowlist first (finding A2), deny list kept as belt and braces.
    # PR-1a: report (triage) turns may also file one code-built ticket.
    assert settings["permissions"]["allow"] == [
        "Bash(hh-say:*)", "Bash(hh-read:*)", "Bash(hh-ops:*)", "Bash(hh-ticket:*)"]
    assert "Bash(sudo:*)" in settings["permissions"]["deny"]
    assert "Edit" in settings["permissions"]["deny"]


def test_child_env_carries_no_secrets_but_headless_flag():
    # Given the listener environment holds both tokens and the prod gate
    env = orchestrator.child_env(
        base={
            "SLACK_BOT_TOKEN": "xo" "xb-test-FAKE",
            "SLACK_APP_TOKEN": "xo" "xp-test-FAKE",
            "HW_SECRETS_ALLOW_PROD": "1",
            "PATH": "/bin",
            "HOME": "/home/test",
            "LANG": "C",
            "TZ": "UTC",
            "CLAUDE_CONFIG_DIR": "/tmp/claude",
            "FAKE_SECRET": "x",
            "PYTHONPATH": "/untrusted",
            "HH_FAKE_SECRET": "x",
        },
        turn_dir="/tmp/turn",
        socket_path="/state/runtime/hh-say.sock",
        turn_id="T1",
    )
    # Then the child carries no token and no prod gate: it only learns where
    # the listener's hh-say socket is and which turn id it serves (A3).
    assert "SLACK_BOT_TOKEN" not in env
    assert "SLACK_APP_TOKEN" not in env
    assert "HW_SECRETS_ALLOW_PROD" not in env
    assert "HH_TOKEN_FILE" not in env
    assert env["ALLOW_HEADLESS_AGENT"] == "1"
    assert env["HH_SAY_SOCKET"] == "/state/runtime/hh-say.sock"
    assert env["HH_TURN_ID"] == "T1"
    assert set(env) == {"PATH", "HOME", "LANG", "TZ", "CLAUDE_CONFIG_DIR", "ALLOW_HEADLESS_AGENT", "HH_SAY_SOCKET", "HH_TURN_ID", "HH_TURN_DIR", "PYTHONPATH"}
    assert "/untrusted" not in env["PYTHONPATH"]
