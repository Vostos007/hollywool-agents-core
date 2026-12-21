"""Public contracts of the native hw-run plugins."""
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from test_hw_run_plugin import fake_hw, make_job  # noqa: F401 — isolated CLI fixture

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools/hw-run/wrap"))


def test_native_plugin_manifests():
    agy = ROOT / "tools/agy-plugins/hw-run"
    manifest = json.loads((agy / "plugin.json").read_text())
    assert manifest["name"] == "hw-run" and manifest["version"]
    assert (agy / "skills/hw-run-task/SKILL.md").is_file()

    codex = ROOT / "tools/codex-plugins"
    market = json.loads((codex / ".agents/plugins/marketplace.json").read_text())
    entry, = market["plugins"]
    assert (market["name"], entry["name"], entry["source"]["source"]) == ("hw-run-tools", "hw-run", "local")
    plugin = codex / entry["source"]["path"]
    manifest = json.loads((plugin / ".codex-plugin/plugin.json").read_text())
    assert manifest["name"] == entry["name"]
    assert (plugin / manifest["skills"] / "hw-run-task/SKILL.md").is_file()


def test_bootstrap_links_shared_entrypoints(tmp_path):
    home = tmp_path / "home"
    codex = home / "codex home"
    home.mkdir()
    commands = ("hw-review", "hw-merge", "hw-board", "hw-ci", "hw-chat")
    sources = ["skills/own", "skills/vendor", *(f"bin/{name}" for name in commands),
               "skills/own/horcachat", "skills/own/repo-split"]
    env = {
        "PATH": os.environ["PATH"], "HOME": str(home), "CODEX_HOME": str(codex),
        "AGENTS_HOME": str(ROOT), "BOOTSTRAP_LINKS_ONLY": "1",
        "BOOTSTRAP_ONLY": ",".join(sources), "PYTHONDONTWRITEBYTECODE": "1",
    }
    for _ in range(2):
        result = subprocess.run([str(ROOT / "install/bootstrap.sh")], env=env,
                                capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, result.stdout + result.stderr
        for base in (home / ".claude", home / ".gemini/config", codex):
            for source in sources[:2]:
                link = base / source
                assert link.is_symlink() and link.resolve(strict=True) == ROOT / source
        # Claude и AGY видят скилл только на верхнем уровне skills/<имя>: /horcachat, /repo-split
        for skill in ("horcachat", "repo-split"):
            for top in (home / f".claude/skills/{skill}", home / f".gemini/config/skills/{skill}"):
                assert top.is_symlink() and top.resolve(strict=True) == ROOT / f"skills/own/{skill}"
                assert (top / "SKILL.md").is_file()
        for name in commands:
            link = home / ".local/bin" / name
            assert link.is_symlink() and link.resolve(strict=True) == ROOT / "bin" / name
            help_result = subprocess.run([str(link), "--help"], env=env,
                                         capture_output=True, text=True, timeout=10)
            assert help_result.returncode == 0 and "usage:" in help_result.stdout.lower()
    assert not (home / ".codex").exists()
    assert {p for p in home.rglob("*") if p.is_symlink()} == {
        *(base / source for base in (home / ".claude", home / ".gemini/config", codex) for source in sources[:2]),
        *(home / ".local/bin" / name for name in commands),
        home / ".claude/skills/horcachat",
        home / ".gemini/config/skills/horcachat",
        home / ".claude/skills/repo-split",
        home / ".gemini/config/skills/repo-split",
    }


@pytest.mark.parametrize("name", ["hw-run-job", "hw-run-job-fallback"])
def test_agy_courier_declares_only_run_command(name):
    role = ROOT / f"tools/agy-plugins/hw-run/agents/{name}.md"
    _, header, _ = role.read_text().split("---", 2)
    assert yaml.safe_load(header)["tools"] == ["run_command"]


@pytest.mark.parametrize("name", ["hw-run-job", "hw-run-job-fallback"])
def test_agy_courier_long_wait_uses_native_completion(name):
    from hw_run_view import WAIT_MAX_DEFAULT_S, WAIT_POLL_S

    plugin = ROOT / "tools/agy-plugins/hw-run"
    role = (plugin / f"agents/{name}.md").read_text()
    assert "start --agy-courier-once --stdin" in role
    assert "Waiting for native completion of HANDLE." in role
    native = re.search(r"`WaitMsBeforeAsync: (\d+)`", role)
    assert int(native[1]) == 10_000  # Max in the shipped run_command schema.
    wait = re.search(r"wait 'JOB_ID' --max-seconds (\d+)", role)
    assert int(native[1]) / 1000 < WAIT_POLL_S < int(wait[1]) == WAIT_MAX_DEFAULT_S
    normalized = " ".join(role.split())
    for instruction in (
        "only one pending native call",
        "retry the wait at most three times in a row within the original deadline",
        "stop calling tools and yield",
        "Ignore notifications for other handles, even if they contain the right job ID and `final: true`",
        "Exit code or a notification without wrapper stdout is not a receipt",
        "Only `final: true` for the expected job ID permits `result`",
        "never repeat an uncertain record",
        "`wait incomplete`", "`job_id: JOB_ID`", "`hw-run-result JOB_ID`",
    ):
        assert instruction in normalized


def test_agy_task_does_not_resume_a_potentially_active_wait():
    task = (ROOT / "tools/agy-plugins/hw-run/skills/hw-run-task/SKILL.md").read_text()
    before_resume, _ = " ".join(task.split()).split("Otherwise use the resume decision.", 1)
    assert "do not resume while any native operation may still be active" in before_resume
    assert "`SYSTEM_MESSAGE`" in before_resume and "same native invocation" in before_resume


def test_agy_task_sends_a_corrected_request_to_a_new_courier():
    # Live 09.12: the orchestrator resent fixed args to the same child and hit
    # agy_start_intent_mismatch; the one-start reservation itself is intended.
    task = " ".join((ROOT / "tools/agy-plugins/hw-run/skills/hw-run-task/SKILL.md").read_text().split())
    assert "Never send a corrected or a repeated `start` request to the same child" in task
    assert "`agy_start_intent_mismatch`, which proves nothing about a worker" in task
    assert "a verbatim repeat gets `agy_start_already_reserved`" in task
    assert ("Only a wrapper validation refusal (`error`, exit 2, no job ID, never an `agy_start_…` rejection)"
            " permits a correction, at most once") in task
    assert "call the first-attempt decision (`courier --shell agy`) again and give the returned role to a new child" in task


def test_agy_long_wait_polls_again_after_native_foreground_window(fake_hw, monkeypatch, capsys):
    import hw_run_view as view

    role = (ROOT / "tools/agy-plugins/hw-run/agents/hw-run-job.md").read_text()
    command = re.search(r"(?m)^python3 .* (wait 'JOB_ID' --max-seconds \d+)$", role)[1]
    job = "job-20260101T000000-ab1234"
    make_job(fake_hw, job, {"state": "done", "rc": 0},
             request={"agent": "glm-pi", "owner": "agy:fixture"})
    now, polls = 0, []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def status(argv, timeout_s):
        assert argv == ["status", job] and timeout_s > 0
        polls.append(now)
        return {"state": "done" if now >= 12 else "running"}, 0

    monkeypatch.setattr(view, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(view, "run_hw", status)
    assert view.main(shlex.split(command.replace("JOB_ID", job))) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert polls == [0, 15]
    assert (receipt["job_id"], receipt["final"]) == (job, True)


def test_other_agy_plugin_frontmatter_does_not_declare_tools():
    agy = ROOT / "tools/agy-plugins"
    couriers = {agy / f"hw-run/agents/{name}.md" for name in ("hw-run-job", "hw-run-job-fallback")}
    for path in set(agy.rglob("*.md")) - couriers:
        text = path.read_text()
        if text.startswith("---\n"):
            _, header, _ = text.split("---", 2)
            assert "tools" not in yaml.safe_load(header), path


@pytest.mark.parametrize("shell,primary,fallback,effort", [("agy", "flash_lite", "flash", None), ("codex", "gpt-6-luna", "gpt-6.1-terra", "low")])
@pytest.mark.parametrize("failure", ["model_unavailable", "format_error", "protocol_error", "quota_exceeded", "timeout"])
def test_courier_fallback(shell, primary, fallback, effort, failure):
    from hw_run_courier import select_courier
    assert select_courier(shell).model == primary
    profile = select_courier(shell, prior_failure=failure)
    assert (profile.model, profile.effort, profile.tier, profile.fallback_reason) == (fallback, effort, "fallback", failure)


@pytest.mark.parametrize("shell,tool", [("agy", "run_command"), ("codex", "exec_command")])
def test_native_courier_roles_and_skill_entrypoints(shell, tool):
    profiles = json.loads((ROOT / "tools/hw-run/wrap/couriers.json").read_text())
    plugin = ROOT / f"tools/{shell}-plugins/hw-run"
    bodies = []
    for name, (model, effort) in zip(("hw-run-job", "hw-run-job-fallback"), profiles[shell], strict=True):
        if shell == "agy":
            _, header, body = (plugin / f"agents/{name}.md").read_text().split("---", 2)
            assert re.search(r"(?m)^name: (\S+)$", header)[1] == name
            assert re.search(r"(?m)^model: (\S+)$", header)[1] == model
        else:
            role = tomllib.loads((plugin / f"agents/{name}.toml").read_text())
            assert (role["name"], role["model"], role["model_reasoning_effort"]) == (name, model, effort)
            body = role["developer_instructions"]
        assert f"`{tool}`" in body
        assert "`resume JOB_ID`" in body
        assert "'HW_RUN_ARGS_EOF'" in body
        bodies.append(body)
    assert bodies[0] == bodies[1], "fallback Courier must retain the primary's restrictions"

    for path in (plugin / "skills").glob("*/SKILL.md"):
        content = path.read_text()
        assert f"`{tool}`" in content, path
        assert not re.search(r"Bash|/hw-run:|~/\.claude/", content), path

    task = (plugin / "skills/hw-run-task/SKILL.md").read_text()
    job = "job-20260101T000000-ab1234"
    commands = re.findall(r'(?m)^python3 "\$\{PLUGIN_ROOT\}/scripts/hw_run_view\.py" courier .+$', task)
    results = []
    for command in commands:
        argv = shlex.split(command.replace("${PLUGIN_ROOT}", str(plugin)).replace("JOB_ID", job))
        result = subprocess.run([sys.executable, *argv[1:]], capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        results.append((payload["action"], payload["role"], payload.get("job_id")))
    assert results == [
        ("dispatch", "hw-run-job", None),
        ("dispatch", "hw-run-job-fallback", None),
        ("reconcile", None, None),
        ("resume", "hw-run-job-fallback", job),
    ]
    assert "native role returned by the resume decision" in task
    assert "Never call\n`start` on a resume request" in bodies[1]


@pytest.mark.parametrize("shell,mode", [("agy", "resume"), ("agy", "start"), ("codex", "resume"), ("codex", "start")])
def test_native_courier_calls_motor(shell, mode, fake_hw, tmp_path, monkeypatch):
    plugin = ROOT / f"tools/{shell}-plugins/hw-run"
    role_name = "hw-run-job" if mode == "start" else "hw-run-job-fallback"
    if shell == "codex":
        role = tmp_path / "codex profile/agents" / f"{role_name}.toml"
        role.parent.mkdir(parents=True)
        role.symlink_to(plugin / "agents" / role.name)
        body = tomllib.loads(role.read_text())["developer_instructions"]
        release = tmp_path / "installed motor"
        motor = release / "bin/hw-run"
        motor.parent.mkdir(parents=True)
        (tmp_path / "bin/hw-run").rename(motor)
        installed = tmp_path / ".local/bin/hw-run"
        installed.parent.mkdir(parents=True)
        installed.symlink_to(os.path.relpath(motor, installed.parent))
        (release / "tools/hw-run").mkdir(parents=True)
        (release / "tools/hw-run/wrap").symlink_to(ROOT / "tools/hw-run/wrap", target_is_directory=True)
        (release / "roster.yaml").symlink_to(ROOT / "roster.yaml")
        monkeypatch.delenv("PLUGIN_ROOT", raising=False)
        monkeypatch.delenv("HW_RUN_ROSTER", raising=False)
    else:
        body = (plugin / f"agents/{role_name}.md").read_text()
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "agy-child-fixture")
        monkeypatch.setenv("PLUGIN_ROOT", str(plugin))
        monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))

    def run(command):
        done = subprocess.run(command, shell=True, cwd=tmp_path, capture_output=True, text=True, timeout=15)
        assert done.returncode == 0, done.stdout + done.stderr
        return json.loads(done.stdout)

    start, wait, *finish = re.findall(r"(?ms)^```bash\n(.*?)\n```", body)
    if mode == "start":
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
        monkeypatch.setenv("HW_FAKE_FINAL_ONLY", "1")
        monkeypatch.setenv("HW_FAKE_SLEEP", "0")
        workdir = str(tmp_path / "work dir")
        args = f"task --agent glm-pi --task-mode implementation --workdir '{workdir}' --owner codex:fixture"
        job = run(start.replace("ORIGINAL_ARGUMENT_LINE", args))["job_id"]
        request = json.loads((fake_hw / job / "request.json").read_text())
        assert request["workdir"] == workdir and request["owner"] == "codex:fixture"
    else:
        job = "job-20260101T000000-ab1234"
        make_job(fake_hw, job, {"state": "done", "rc": 0},
                           request={"agent": "glm-pi", "owner": f"{shell}:fixture"},
                           result={"job_id": job, "status": "ok", "rc": 0, "answer": ""})

    final = run(wait.replace("JOB_ID", job))
    assert final["job_id"] == job and final["final"] is True
    assert not list(tmp_path.rglob("*.outcome.json"))
    if shell == "agy":
        finish = finish[0].splitlines()
    result, outcome = [run(command.replace("JOB_ID", job)) for command in finish]
    assert result["job_id"] == job
    expected = ("ok", 0) if mode == "start" else ("degraded", 1)
    assert (outcome["category"], outcome["streak"]) == expected
    calls = (tmp_path / "fake_calls.log").read_text().splitlines()
    if mode == "start":
        task, *calls = (call for call in calls if call != "list")
        assert task == args.replace(f"'{workdir}'", workdir)
    assert calls == [f"status {job}", f"result {job}"]
    outcomes = tmp_path / ".local/state/hw-run/wrap"
    assert [path.name for path in outcomes.glob("*.outcome.json")] == [f"{job}.outcome.json"]


def test_courier_failure_classification():
    from hw_run_courier import classify_courier_failure
    assert classify_courier_failure("model not found", 1) == "model_unavailable"
    assert classify_courier_failure("bad report") == "format_error"
    assert classify_courier_failure("категория: ok\nсерия: 0") is None


def test_courier_report_does_not_classify_answer_as_failure():
    from hw_run_courier import classify_courier_failure
    assert classify_courier_failure("категория: ok\nсерия: 0\nответ: исправил timeout и rate limit в тесте", rc=0) is None


def test_courier_report_headers_must_be_first():
    from hw_run_courier import classify_courier_failure
    assert classify_courier_failure("чужой текст\nещё текст\nещё текст\nещё текст\nкатегория: ok\nсерия: 0") == "format_error"


def test_courier_cli_and_no_fallback():
    from hw_run_courier import select_courier
    assert select_courier("claude", prior_failure="format_error").model == "haiku"
    with pytest.raises(ValueError):
        select_courier("unknown")
    script = ROOT / "tools/hw-run/wrap/hw_run_courier.py"
    result = subprocess.run([sys.executable, str(script), "select", "--shell", "agy", "--failure", "format_error"], capture_output=True, text=True)
    assert result.returncode == 0
    assert json.loads(result.stdout)["model"] == "flash"


def run_view(shell, *args, input=""):
    view = ROOT / f"tools/{shell}-plugins/hw-run/scripts/hw_run_view.py"
    return subprocess.run([sys.executable, str(view), *args], input=input,
                          capture_output=True, text=True, timeout=10)


@pytest.mark.parametrize("shell,primary,fallback", [
    ("agy", "flash_lite", "flash"), ("codex", "gpt-6-luna", "gpt-6.1-terra"),
])
def test_native_view_courier_dispatch(shell, primary, fallback):
    def decide(*args, input=""):
        result = run_view(shell, "courier", "--shell", shell, *args, input=input)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    fresh = decide()
    assert (fresh["action"], fresh["role"], fresh["model"]) == ("dispatch", "hw-run-job", primary)
    for failure in ("model_unavailable", "format_error"):
        confirmed = decide("--failure", failure, "--no-start")
        assert (confirmed["action"], confirmed["role"], confirmed["model"], confirmed["fallback_reason"]) == (
            "dispatch", "hw-run-job-fallback", fallback, failure,
        )
        ambiguous = decide("--failure", failure)
        assert (ambiguous["action"], ambiguous["role"]) == ("reconcile", None)
    for args, report in [
        (("--reconcile",), ""),
        (("--failure", "timeout"), ""),
        (("--classify-stdin", "--classify-rc", "1"), "quota exceeded"),
        (("--classify-stdin", "--failure", "model_unavailable", "--no-start"), "model not found"),
        (("--reconcile", "--failure", "model_unavailable", "--no-start"), ""),
        (("--classify-stdin",), "категория: ok\nсерия: 0"),
        (("--no-start",), ""),
    ]:
        ambiguous = decide(*args, input=report)
        assert (ambiguous["action"], ambiguous["role"]) == ("reconcile", None)
    job = "job-20260101T000000-ab1234"
    existing = decide("--failure", "format_error", "--no-start", "--job-id", job)
    assert (existing["action"], existing["role"], existing["job_id"]) == ("resume", "hw-run-job-fallback", job)
    assert existing["role_when"] == "original_courier_unavailable"
    assert "role_when" not in fresh
    assert run_view(shell, "courier", "--shell", shell, "--job-id", f"{job}\nother").returncode == 2
    assert run_view(shell, "courier", "--shell", "invalid").returncode == 2


@pytest.mark.parametrize("role", ["hw-run-job", "hw-run-job-fallback"])
def test_courier_define_matches_installed_agent_file(role):
    plugin = ROOT / "tools/agy-plugins/hw-run"
    result = run_view("agy", "courier", "--shell", "agy", "--define", role)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    text = (plugin / f"agents/{role}.md").read_bytes().decode()
    lines = text.split("\n")
    close = lines.index("---", 1)
    body = "\n".join(lines[close + 1:])  # split/join без потерь: тело побайтно
    meta = yaml.safe_load("\n".join(lines[1:close]))
    root = (plugin / "scripts/hw_run_view.py").resolve().parents[1]
    assert payload["action"] == "define" and payload["role"] == role
    assert payload["define_subagent"] == {
        "Name": f"{role}-local",
        "Description": meta["description"],
        "SystemPrompt": (f"PLUGIN_ROOT is {root} (use this absolute path in place of ${{PLUGIN_ROOT}})."
                         f"\n\n{body}"),
        "EnableWriteTools": False,
    }
    profiles = json.loads((ROOT / "tools/hw-run/wrap/couriers.json").read_text())
    model = profiles["agy"][0 if role == "hw-run-job" else 1][0]
    assert meta["model"] == model
    assert payload["invoke_subagent"] == {"TypeName": f"{role}-local", "Model": model}


def test_courier_define_refuses_wrong_shell_and_unknown_role():
    for argv in (("--shell", "codex", "--define", "hw-run-job"),
                 ("--shell", "agy", "--define", "hw-run-job-other"),
                 ("--shell", "agy", "--define", "hw-run-job-fallback-local")):
        result = run_view("agy", "courier", *argv)
        assert result.returncode == 2, argv
        assert json.loads(result.stdout).keys() == {"error"}


def test_courier_define_refuses_root_without_plugin_manifest():
    motor = ROOT / "tools/hw-run/wrap/hw_run_view.py"
    result = subprocess.run([sys.executable, str(motor), "courier", "--shell", "agy",
                             "--define", "hw-run-job"], capture_output=True, text=True,
                            timeout=10, check=False)
    assert result.returncode == 2
    assert json.loads(result.stdout).keys() == {"error"}


def _fake_plugin(root: Path, *, name: str = "hw-run-job", manifest: str = "hw-run") -> Path:
    (root / "scripts").mkdir(parents=True)
    (root / "plugin.json").write_text(json.dumps({"name": manifest}))
    (root / "agents").mkdir()
    (root / "agents/hw-run-job.md").write_text(
        '---\n'
        f'name: {name}\n'
        'description: "Carry the job."\n'
        'model: flash_lite\n'
        '---\n'
        '\n'
        'Body text.\n')
    return root / "scripts/hw_run_view.py"


def test_courier_define_builds_from_fake_plugin_file(tmp_path):
    from hw_run_view import _define_payload

    entry = _fake_plugin(tmp_path / "ok")
    payload = _define_payload("hw-run-job", entry)
    root = entry.resolve().parents[1]
    assert payload == {
        "action": "define",
        "role": "hw-run-job",
        "define_subagent": {
            "Name": "hw-run-job-local",
            "Description": "Carry the job.",
            "SystemPrompt": (f"PLUGIN_ROOT is {root} (use this absolute path in place of ${{PLUGIN_ROOT}})."
                             "\n\n\nBody text.\n"),
            "EnableWriteTools": False,
        },
        "invoke_subagent": {"TypeName": "hw-run-job-local", "Model": "flash_lite"},
    }


def test_courier_define_refuses_fake_plugin_roots(tmp_path):
    from hw_run_view import ViewError, _define_payload

    with pytest.raises(ViewError):  # frontmatter name does not match the role
        _define_payload("hw-run-job", _fake_plugin(tmp_path / "name", name="other"))
    with pytest.raises(ViewError):  # plugin.json declares another plugin
        _define_payload("hw-run-job", _fake_plugin(tmp_path / "manifest", manifest="other-plugin"))
    base = tmp_path / "missing"
    entry = _fake_plugin(base)
    (base / "agents/hw-run-job.md").unlink()
    with pytest.raises(ViewError):  # agents/<role>.md missing
        _define_payload("hw-run-job", entry)
    base = tmp_path / "outside"
    entry = _fake_plugin(base / "plug")
    agent = base / "plug/agents/hw-run-job.md"
    agent.rename(base / "real-role.md")
    agent.symlink_to(base / "real-role.md")
    with pytest.raises(ViewError):  # agents/<role>.md is a symlink outside the plugin root
        _define_payload("hw-run-job", entry)


def test_courier_define_resolves_plugin_root_from_argv0(monkeypatch):
    from hw_run_view import _define_payload

    entry = ROOT / "tools/agy-plugins/hw-run/scripts/hw_run_view.py"
    monkeypatch.setattr(sys, "argv", [str(entry), "courier"])
    assert _define_payload("hw-run-job")["role"] == "hw-run-job"


def test_agy_task_defines_missing_role_from_plugin_file():
    task = " ".join((ROOT / "tools/agy-plugins/hw-run/skills/hw-run-task/SKILL.md").read_text().split())
    assert "not found or not allowed" in task
    assert "positive evidence the Courier never ran" in task
    assert '`python3 "${PLUGIN_ROOT}/scripts/hw_run_view.py" courier --shell agy --define ROLE`' in task
    assert "pass its `define_subagent` object unchanged to `define_subagent`" in task
    assert "`invoke_subagent` with its `TypeName` and `Model` and the same request and role" in task
    assert "Never write or shorten the Courier prompt by hand" in task
    assert "never enable write tools for it" in task
    assert ("A `define` refusal, or a defined Courier that cannot run `run_command`, → stop and report") in task


def test_board_hook_falls_back_to_checkout_via_link(tmp_path):
    root = ROOT / "tools/agy-plugins/hw-run"
    link = tmp_path / "plugin link"
    link.symlink_to(root)
    hook = json.loads((root / "hooks.json").read_text())["hw-run-board"]["SessionStart"][0]
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "HW_BOARD_DB": str(tmp_path / "board.db"),
           "PLUGIN_ROOT": str(link)}
    result = subprocess.run(hook["command"], shell=True, cwd=tmp_path, text=True, capture_output=True,
                            env=env, timeout=10, input='{"hookEventName":"SessionStart","conversationId":"test-b3"}')
    assert result.returncode == 0 and result.stdout == "{}\n", result.stderr
    assert (tmp_path / "board.db").is_file()


@pytest.mark.parametrize("laid_out_release", [False, True])
def test_board_hook_uses_fallback_only_in_release_layout(tmp_path, laid_out_release):
    tree = tmp_path / "release or cache"
    plugin = tree / "tools/agy-plugins/hw-run"
    plugin.mkdir(parents=True)
    hook_path = plugin / "hooks.json"
    hook_path.write_bytes((ROOT / "tools/agy-plugins/hw-run/hooks.json").read_bytes())
    sibling = tree / "tools/hw-board/session_hook.py"
    sibling.parent.mkdir()
    sibling.write_text('print(\'{"fixture": true}\')\n')
    if laid_out_release:
        motor = tree / "bin/hw-run"
        motor.parent.mkdir()
        motor.touch(mode=0o700)
        view = tree / "tools/hw-run/wrap/hw_run_view.py"
        view.parent.mkdir(parents=True)
        view.touch()
        (tree / "RELEASE_SHA").write_text("a" * 40 + "\n")
    command = json.loads(hook_path.read_text())["hw-run-board"]["SessionStart"][0]["command"]
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PLUGIN_ROOT": str(plugin)}
    result = subprocess.run(command, shell=True, cwd=tmp_path, text=True, capture_output=True, env=env, timeout=10)
    expected = {"fixture": True} if laid_out_release else {}
    assert result.returncode == 0 and json.loads(result.stdout) == expected, result.stderr


def test_board_hook_prefers_installed_motor_and_preserves_its_status(tmp_path):
    release = tmp_path / "installed release"
    motor = release / "bin/hw-run"
    motor.parent.mkdir(parents=True)
    motor.touch(mode=0o700)
    launcher = tmp_path / ".local/bin/hw-run"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(motor)
    script = release / "tools/hw-board/session_hook.py"
    script.parent.mkdir(parents=True)
    script.write_text("raise SystemExit(7)\n")
    root = ROOT / "tools/agy-plugins/hw-run"
    command = json.loads((root / "hooks.json").read_text())["hw-run-board"]["SessionStart"][0]["command"]
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PLUGIN_ROOT": str(root),
           "HW_BOARD_DB": str(tmp_path / "board.db")}
    result = subprocess.run(command, shell=True, cwd=tmp_path, text=True, capture_output=True, env=env, timeout=10,
                            input='{"hookEventName":"SessionStart","conversationId":"wrong-hook"}')
    assert result.returncode == 7, result.stderr
    assert not (tmp_path / "board.db").exists()


@pytest.mark.parametrize("plugin_root", [False, True])
def test_board_hook_resolves_installed_motor_outside_release(tmp_path, plugin_root):
    cached = tmp_path / "plugin cache/hw-run"
    cached.mkdir(parents=True)
    hook_path = ROOT / "tools/agy-plugins/hw-run/hooks.json"
    (cached / "hooks.json").write_bytes(hook_path.read_bytes())
    command = json.loads((cached / "hooks.json").read_text())["hw-run-board"]["SessionStart"][0]["command"]
    launcher = tmp_path / ".local/bin/hw-run"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(ROOT / "bin/hw-run")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "HW_BOARD_DB": str(tmp_path / "board.db")}
    if plugin_root:
        env["PLUGIN_ROOT"] = str(cached)
    result = subprocess.run(command, shell=True, cwd=cached, env=env, capture_output=True, text=True, timeout=10,
                            input='{"hookEventName":"SessionStart","conversationId":"cached-hook-test"}')
    assert result.returncode == 0 and json.loads(result.stdout) == {}, result.stderr
    board = subprocess.run([sys.executable, str(ROOT / "tools/hw-board/hw_board.py"), "ls"], env=env,
                           capture_output=True, text=True, check=True, timeout=10)
    assert "agy:cached-hook-test" in board.stdout


def test_view_health_interface():
    view = ROOT / "tools/agy-plugins/hw-run/scripts/hw_run_view.py"
    result = subprocess.run([sys.executable, str(view), "health", "--help"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("name", ["view", "state", "classify"])
def test_shims_share_engine(name):
    import importlib.util
    engine_path = ROOT / "tools/hw-run/wrap" / f"hw_run_{name}.py"
    for shell in ("claude", "agy", "codex"):
        path = ROOT / f"tools/{shell}-plugins/hw-run/scripts/hw_run_{name}.py"
        spec = importlib.util.spec_from_file_location(f"shim_{shell}_{name}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        assert Path(module._real.__file__).resolve() == engine_path
        assert len(path.read_text().splitlines()) < 100
