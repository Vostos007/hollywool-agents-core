"""Prototype tests for hw_run: fake agent CLIs on PATH, synthetic roster, no network."""

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402

ROSTER = textwrap.dedent(
    """
    # can — роли, как в живом roster.yaml: прямой запуск проверяет роль запускаемой модели, а
    # запись агента — её fallback (hw_run._check_route, владелец 30.11); у тестовых агентов без
    # реального прототипа (pi-levels, plain-pi) обе роли, чтобы они шли в любом режиме.
    models:
      - id: glm-pi
        launch: pi --provider zai-coding-cn --model glm-5.3-flash
        can: [worker, reviewer]
        hw_run:
          cli: pi
          provider: zai-coding-cn
          default_model: glm-5.3-flash
          models:
            glm-5.3-flash:
              efforts: {low: low, high: high, max: max}
            glm-5.3:
              efforts: {high: high}
              default_effort: high
      - id: zen-deepseek
        launch: opencode2
        can: [worker]
        hw_run:
          cli: opencode2
          default_model: opencode/deepseek-v4.1-flash-free
          models:
            opencode/deepseek-v4.1-flash-free:
              efforts: {}
      - id: glm-5.3
        can: [worker, reviewer]
        hw_run:
          cli: opencode2
          default_model: zai-coding-plan/glm-5.3
          models:
            zai-coding-plan/glm-5.3:
              efforts: {low: low, high: high}
      - id: agy
        can: [worker, reviewer]
        hw_run:
          cli: agy
          default_model: gemini-4-neon
          models:
            gemini-4-neon:
              efforts:
                low: gemini-4-neon-low
                high: gemini-4-neon-high
              default_effort: high
      - id: grok
        can: [reviewer]
        hw_run:
          cli: cursor-agent
          default_model: grok-4.7
          models:
            grok-4.7:
              efforts: {low: grok-4.7-low, high: grok-4.7-high}
              default_effort: high
      - id: cursor-composer
        can: [worker]
        hw_run:
          cli: cursor-agent
          default_model: composer-2.5
          models:
            composer-2.5:
              efforts: {}
      - id: codex-worker
        launch: codex --model gpt-6-luna
      - id: pi-levels
        can: [worker, reviewer]
        hw_run:
          cli: pi
          provider: prov
          default_model: mdl
          models:
            mdl:
              efforts: {low: low, medium: medium, high: high}
      - id: plain-pi
        can: [worker, reviewer]
        hw_run:
          cli: pi
          provider: prov
          default_model: mdl
          models:
            mdl:
              efforts: {}
      - id: opus
        can: [reviewer]
    """
)


def _pb_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _pb_varint_field(field: int, value: int) -> bytes:
    return _pb_varint(field << 3) + _pb_varint(value)


def _pb_bytes_field(field: int, payload: bytes) -> bytes:
    return _pb_varint((field << 3) | 2) + _pb_varint(len(payload)) + payload


def _agy_gen_row(model: str, *, text: bytes = b"") -> bytes:
    """A gen_metadata row in the real layout (agy 1.5.23, live 03.12): the generating model
    sits at protobuf field 3 -> subfield 28; the sibling fields are config and prompt text,
    never model proof (see fixtures/agy_gen_metadata_neon_low.bin for the real bytes)."""
    setup = _pb_varint_field(1, 1534) + _pb_varint_field(6, 262144) + _pb_bytes_field(28, model.encode())
    row = _pb_bytes_field(3, setup)
    if text:
        row += _pb_bytes_field(1, text)  # the prompt/context field of a real row
    return row


@pytest.fixture
def plain_env(tmp_path, monkeypatch):
    """Synthetic roster, jobs folder and fake-CLI PATH; release admission is NOT replaced."""
    roster = tmp_path / "roster.yaml"
    roster.write_text(ROSTER, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(synthetic_registry(tmp_path / "models.yaml")))
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path / "jobs"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # the agy review guard reads ~/.gemini
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    # Review runs inside bwrap, which hides /tmp where these fake CLIs live: the sandbox is off here
    # and tested in test_hw_run_bwrap.py (an empty tuple means no wrapper).
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ())
    # agy's conversation metadata is its only model proof: a default conversation that names the
    # synthetic roster's default agy model, so a fake agy reply with conversation_id c1 verifies.
    monkeypatch.setenv(
        "HW_RUN_AGY_DB_DIR", str(_agy_db(tmp_path / "default-agy", "gen_metadata", _agy_gen_row("gemini-4-neon-high")))
    )
    return bin_dir


def agent_with(cli: str) -> str:
    """The first synthetic-roster agent that runs through the given program."""
    import yaml

    return next(e["id"] for e in yaml.safe_load(ROSTER)["models"] if (e.get("hw_run") or {}).get("cli") == cli)


def synthetic_registry(path: Path) -> Path:
    """A canonical registry (models.yaml shape) holding exactly the synthetic roster's models."""
    import yaml

    seen: dict[str, set] = {}
    for entry in yaml.safe_load(ROSTER)["models"]:
        block = entry.get("hw_run") or {}
        for key, spec in (block.get("models") or {}).items():
            seen.setdefault(key, set()).add(block["cli"])
            for token in ((spec or {}).get("efforts") or {}).values():  # final ids of agy/cursor
                seen.setdefault(token, set()).add(block["cli"])
    lines = ["models:"]
    for key, clis in seen.items():
        lines += [f"  {key}:", f"    runtimes: [{', '.join(sorted(clis))}]"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def env(plain_env, monkeypatch):
    return plain_env


@pytest.fixture(autouse=True)
def no_prior_art_gate(monkeypatch):
    """Раздел «Готовые решения» проверяет test_hw_run_prior_art.py. Прочие тесты запускают задания с короткими
    синтетическими промптами: проверка раздела там не предмет теста. Соседние файлы импортируют эту фикстуру."""
    monkeypatch.setattr(hw_run, "prior_art_problem", lambda prompt: None)


def fake(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(body), encoding="utf-8")
    path.chmod(0o755)


def read(job_dir: Path, name: str) -> dict:
    return json.loads((job_dir / name).read_text(encoding="utf-8"))


READ_ONLY_RULES = [
    {"action": "*", "resource": "*", "effect": "allow"},  # defaults from the global config
    {"action": "gbrain_put_page", "resource": "*", "effect": "ask"},
    {"action": "*", "resource": "*", "effect": "deny"},  # hw-review starts here
    {"action": "read", "resource": "*", "effect": "allow"},
    {"action": "read", "resource": "*.env", "effect": "deny"},
    {"action": "grep", "resource": "*", "effect": "allow"},
    {"action": "glob", "resource": "*", "effect": "allow"},
    {"action": "list", "resource": "*", "effect": "allow"},
]


def agents_json(rules=READ_ONLY_RULES, agent="hw-review") -> str:
    return json.dumps([{"id": "build", "permissions": []}, {"id": agent, "permissions": rules}])


def export_json(model="zai-coding-plan/glm-5.3", variant=None, agent="hw-review", session="ses_1") -> str:
    provider, _, model_id = model.partition("/")
    session_model = {"id": model_id, "providerID": provider}
    if variant:
        session_model["variant"] = variant
    assistant = {"type": "assistant", "id": "msg_export_assistant", "agent": agent,
                 "model": dict(session_model)}
    return json.dumps(
        {
            "info": {"id": session, "model": session_model},
            "messages": [
                {"type": "user", "id": "msg_export_user"},
                assistant,
                {"type": "idle", "id": "msg_export_idle", "outcome": "succeeded"},
            ],
        }
    )


def fake_opencode2(bin_dir: Path, run_body: str, *, agents: str | None = None, export: str | None = None):
    """opencode2 stub: `debug agents` and `session export` answer, anything else is the run."""
    agents = agents_json() if agents is None else agents
    export = export_json() if export is None else export
    body = (
        'if [ "$1" = debug ]; then cat <<\'E_AGENTS\'\n' + agents + "\nE_AGENTS\nexit 0; fi\n"
        'if [ "$1" = session ]; then cat <<\'E_EXPORT\'\n' + export + "\nE_EXPORT\nexit 0; fi\n"
        + textwrap.dedent(run_body)
    )
    fake(bin_dir, "opencode2", body)


OC_TEXT = """
echo '{"type":"text","part":{"text":"ok","sessionID":"ses_1"}}'
echo '{"type":"step_finish","part":{"reason":"stop"}}'
"""

CURSOR_MODELS = (
    "Available models\n\nauto - Auto (default)\ncomposer-2.5 - Composer 2.5 (current)\n"
    "grok-4.7-low - Grok 4.7  Low\ngrok-4.7-high - Grok 4.7  High\u200b\u200b\n"
)


def fake_cursor(bin_dir: Path, init_model: str, answer: str = "ok", *, models: str = CURSOR_MODELS):
    init = json.dumps({"type": "system", "subtype": "init", "model": init_model, "session_id": "c1"})
    result = json.dumps(
        {"type": "result", "subtype": "success", "is_error": False, "result": answer, "session_id": "c1"}
    )
    body = (
        'if [ "$1" = --list-models ]; then cat <<\'E_MODELS\'\n' + models + "\nE_MODELS\nexit 0; fi\n"
        f"echo '{init}'\necho '{result}'\n"
    )
    fake(bin_dir, "cursor-agent", body)


def _dies_soon(pid: int, within_s: float = 3) -> bool:
    """True while the pid is still alive after `within_s` (zombies count as dead)."""
    deadline = time.monotonic() + within_s
    while time.monotonic() < deadline and hw_run.pid_alive(pid):
        time.sleep(0.05)
    return hw_run.pid_alive(pid)


class TestBuildArgv:
    def test_pi_uses_roster_model_provider_and_all_tools(self, env, tmp_path):
        argv = hw_run.build_argv("glm-pi", "hi", effort="max")
        assert argv[0] == "pi"
        assert ["--provider", "zai-coding-cn"] == argv[argv.index("--provider") :][:2]
        assert ["--model", "glm-5.3-flash"] == argv[argv.index("--model") :][:2]
        assert ["--thinking", "max"] == argv[argv.index("--thinking") :][:2]
        # Owner decision 28.10: every built-in tool incl. bash/edit/write, MCP stays on, no sandbox.
        # codemode is named so MCP servers with the default codemode exposure (codegraph, serena,
        # graphify, gbrain) are reachable; without it `--tools` leaves them undeclared.
        assert ["--tools", "read,grep,find,ls,bash,edit,write,codemode"] == argv[argv.index("--tools") :][:2]
        assert "--approve" in argv
        for gone in ("--no-mcp", "--no-skills", "--no-approve"):
            assert gone not in argv
        # The discovered lane-guard extension (pi_jev.ts) blocks every non-read bash call in a tree
        # without GUARD_POLICY.json; JEV_PI=off does not lift that. Owner decision 28.10: full
        # access, so hw-run drops discovered extensions and keeps only the built-in MCP/codemode.
        assert "--no-extensions" in argv
        loaded = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
        assert loaded == ["builtin:mcp", "builtin:codemode", "builtin:tool-search"]
        assert argv[-1] == "hi"

    def test_opencode2_takes_model_from_the_roster_hw_run_block(self, env):
        argv = hw_run.build_argv("zen-deepseek", "hi")
        assert argv[:2] == ["opencode2", "run"]
        assert ["-m", "opencode/deepseek-v4.1-flash-free"] == argv[argv.index("-m") :][:2]

    def test_agy_always_sets_print_timeout_below_limit(self, env):
        argv = hw_run.build_argv("agy", "hi", timeout_s=60)
        assert ["--print-timeout", "55s"] == argv[argv.index("--print-timeout") :][:2]

    def test_agy_without_ceiling_does_not_use_stall_threshold(self, env):
        argv = hw_run.build_argv("agy", "hi", timeout_s=None)
        assert ["--print-timeout", f"{hw_run.AGY_NO_LIMIT_S}s"] == argv[argv.index("--print-timeout") :][:2]

    def test_agy_print_timeout_for_the_three_limit_shapes(self, env):
        """An explicit ceiling is respected; otherwise agy's required value is 30 days."""
        cases = [
            ({"timeout_s": 60}, "55s"),
            ({"timeout_s": None}, f"{hw_run.AGY_NO_LIMIT_S}s"),
        ]
        for kwargs, value in cases:
            argv = hw_run.build_argv("agy", "hi", **kwargs)
            assert ["--print-timeout", value] == argv[argv.index("--print-timeout") :][:2]

    def test_cursor_runs_with_every_bypass_flag_and_no_ask_mode(self, env):
        argv = hw_run.build_argv("grok", "hi")
        for flag in ("--yolo", "--trust", "--approve-mcps"):
            assert flag in argv
        assert ["--sandbox", "disabled"] == argv[argv.index("--sandbox") :][:2]
        assert "--mode" not in argv

    def test_agent_without_hw_run_block_is_refused(self, env):
        with pytest.raises(hw_run.HwRunError, match="no hw_run block"):
            hw_run.build_argv("opus", "hi")

    def test_effort_for_a_model_without_levels_is_refused(self, env):
        with pytest.raises(hw_run.HwRunError, match="accepts no effort"):
            hw_run.build_argv("plain-pi", "hi", effort="high")


class TestRun:
    def test_success_returns_result_and_writes_job_files(self, env):
        fake(
            env,
            "pi",
            """
            echo '{"type":"session","id":"s1"}'
            echo '{"type":"message_end","message":{"role":"assistant","model":"glm-5.3-flash","thinkingLevel":"high","content":[{"type":"text","text":"ok"}]}}'
            echo '{"type":"agent_end"}'
        """,
        )
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok"
        assert result["answer"] == "ok"
        assert result["reported_model"] == "glm-5.3-flash"
        job = Path(result["job_dir"])
        for name in (
            "request.json",
            "command.json",
            "stdout.txt",
            "stderr.txt",
            "status.json",
            "result.json",
        ):
            assert (job / name).exists(), name
        assert read(job, "status.json")["state"] == "done"

    def test_stdin_is_closed_so_reading_cli_does_not_hang(self, env):
        fake(
            env,
            "pi",
            """
            cat >/dev/null
            echo '{"type":"message_end","message":{"role":"assistant","model":"glm-5.3-flash","thinkingLevel":"high","content":[{"type":"text","text":"ok"}]}}'
            echo '{"type":"agent_end"}'
        """,
        )
        assert hw_run.run_task("glm-pi", "hi", timeout_s=5, start_timeout_s=3)["status"] == "ok"

    def test_no_output_within_start_timeout_is_no_start(self, env):
        # своя папка: чужая запись в общей (соседний набор тестов) сошла бы за признак жизни агента
        fake(env, "pi", "sleep 30\n")
        result = hw_run.run_task("glm-pi", "hi", workdir=env, timeout_s=20, start_timeout_s=1)
        assert result["status"] == "failed" and result["reason"] == "no_start"
        assert not hw_run.pid_alive(read(Path(result["job_dir"]), "status.json")["pid"])

    def test_no_start_tail_is_not_the_kill_echo(self, env):
        # Регрессия: pi молчал на старте, hw-run убил группу,
        # умирающий CLI успел написать в stderr «Terminated» и выйти с 1 — и в журнал
        # образцом ошибки попало эхо собственного убийства. no_start по построению
        # значит «агент не вывел ничего»: хвост в образце обязан быть пустым, иначе все
        # no_start-задания расползаются по разным подписям из шума остановки.
        fake(
            env,
            "pi",
            """
            trap 'echo Terminated >&2; exit 1' TERM
            sleep 30
        """,
        )
        result = hw_run.run_task("glm-pi", "hi", workdir=env, timeout_s=20, start_timeout_s=1)
        assert result["status"] == "failed" and result["reason"] == "no_start"
        assert result["rc"] == 1
        assert result["stderr_tail"] == ""

    def test_no_start_keeps_opencode2_session_for_interrupt(self, env, tmp_path):
        """Чистка образца no_start не должна ослепить остановку opencode2: id сессии,
        который умирающий процесс напечатал после убийства, нужен _interrupt_opencode2
        (ночь 2026-11-23: чистить образец и сохранить данные остановки — оба требования)."""
        marker = tmp_path / "opencode-interrupt.marker"
        body = """
            if [ "$1" = api ]; then echo '{"interrupted":true}' > __MARKER__; exit 0; fi
            trap 'echo "{\\"sessionID\\":\\"ses_n0st4rt\\"}"; exit 0' TERM
            sleep 30
        """.replace("__MARKER__", str(marker))
        fake(env, "opencode2", body)
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env,
                                 timeout_s=20, start_timeout_s=1)
        assert result["status"] == "failed" and result["reason"] == "no_start"
        assert result["stderr_tail"] == ""  # образец чист
        assert marker.exists()  # сессия для остановки найдена в исходном stdout

    @pytest.mark.parametrize("answer, alive", [('{"interrupted":true}', False), ('{"interrupted":false}', True), ("", True)])
    def test_unconfirmed_opencode2_stop_is_visible(self, env, answer, alive):
        """#527: общий сервис не подтвердил остановку сессии — статус говорит, что она может ещё писать."""
        fake(env, "opencode2", """
            if [ "$1" = api ]; then echo '__ANSWER__'; exit 0; fi
            echo '{"sessionID":"ses_al1ve"}'
            sleep 30
        """.replace("__ANSWER__", answer))
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env,
                                 timeout_s=2, start_timeout_s=5)
        assert result["status"] == "failed"
        assert read(Path(result["job_dir"]), "status.json").get("survivors_unverified", False) is alive

    def test_overall_timeout_kills_and_reports(self, env):
        fake(
            env,
            "pi",
            """
            echo '{"type":"session","id":"s1"}'
            sleep 30
        """,
        )
        result = hw_run.run_task("glm-pi", "hi", timeout_s=2, start_timeout_s=1)
        assert result["status"] == "failed" and result["reason"] == "timeout"

    def test_long_running_worker_with_progress_is_not_killed(self, env, monkeypatch):
        """No ceiling by default: visible progress keeps a worker alive as long as it moves."""
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.2)
        fake(
            env,
            "pi",
            """
            echo '{"type":"session","id":"s1"}'
            for i in $(seq 12); do echo "working $i"; sleep 0.3; done
            echo '{"type":"message_end","message":{"role":"assistant","model":"glm-5.3-flash","thinkingLevel":"high","content":[{"type":"text","text":"ok"}]}}'
            echo '{"type":"agent_end"}'
        """,
        )
        result = hw_run.run_task("glm-pi", "hi", start_timeout_s=2, stall_timeout_s=1)
        assert result["status"] == "ok"
        assert result["timeout_s"] is None and "stall_timeout_s" in result

    def test_stalled_worker_stops_with_reason(self, env, monkeypatch):
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.2)
        fake(
            env,
            "pi",
            """
            echo '{"type":"session","id":"s1"}'
            sleep 30
        """,
        )
        result = hw_run.run_task("glm-pi", "hi", start_timeout_s=2, stall_timeout_s=1)
        assert result["status"] == "failed" and result["reason"] == "stalled"
        assert result["idle_s"] >= 1
        assert read(Path(result["job_dir"]), "result.json")["reason"] == "stalled"
        assert not hw_run.pid_alive(read(Path(result["job_dir"]), "status.json")["pid"])

    def test_worker_editing_files_is_not_stalled(self, env, tmp_path, monkeypatch):
        """A silent worker that edits its git workdir is alive: the workdir fingerprint moves."""
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.2)
        repo = tmp_path / "repo"
        repo.mkdir()

        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

        git("init", "-q")
        git("config", "user.email", "test@example.test")
        git("config", "user.name", "test")
        (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        git("add", "seed.txt")
        git("commit", "-qm", "seed")
        fake(
            env,
            "pi",
            """
            echo '{"type":"session","id":"s1"}'
            for i in $(seq 12); do echo "edit $i" >> work.txt; sleep 0.3; done
            echo '{"type":"message_end","message":{"role":"assistant","model":"glm-5.3-flash","thinkingLevel":"high","content":[{"type":"text","text":"ok"}]}}'
            echo '{"type":"agent_end"}'
        """,
        )
        result = hw_run.run_task("glm-pi", "hi", start_timeout_s=2, stall_timeout_s=1, workdir=repo)
        assert result["reason"] != "stalled"

    def test_task_default_has_no_ceiling(self, env, monkeypatch):
        """argparse default is None, and run_task without timeout_s kills nothing by the clock."""
        captured = {}
        real_run_task = hw_run.run_task

        def capture(agent, prompt, **kwargs):
            captured.update(kwargs, agent=agent)
            return {"status": "ok", "reason": None, "job_dir": ""}

        monkeypatch.setattr(hw_run, "run_task", capture)
        assert hw_run.main(["task", "--agent", "glm-pi", "hi"]) == 0
        assert captured["timeout_s"] is None
        assert captured["stall_timeout_s"] == hw_run.STALL_TIMEOUT_S
        # No ceiling and observation off: the only kill path left is the clock, and the job still
        # finishes ok after a sleep that any wall-clock default would have cut.
        monkeypatch.setattr(hw_run, "run_task", real_run_task)
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.2)
        fake(
            env,
            "pi",
            """
            sleep 2
            echo '{"type":"message_end","message":{"role":"assistant","model":"glm-5.3-flash","thinkingLevel":"high","content":[{"type":"text","text":"ok"}]}}'
            echo '{"type":"agent_end"}'
        """,
        )
        result = hw_run.run_task("glm-pi", "hi", start_timeout_s=3, stall_timeout_s=0)
        assert result["status"] == "ok"

    def test_pi_without_agent_end_is_incomplete(self, env):
        fake(env, "pi", """echo '{"type":"session","id":"s1"}'\n""")
        result = hw_run.run_task("glm-pi", "hi", timeout_s=5, start_timeout_s=3)
        assert result["status"] == "failed" and result["reason"] == "incomplete"

    def test_stats_uses_captured_pi_usage_after_stdout_is_pruned(self, env, monkeypatch, capsys):
        import hw_work_stats

        scans = []
        scan = hw_run.hw_scores.stdout_output_tokens

        def track_scan(path, **kwargs):
            scans.append(Path(path))
            return scan(path, **kwargs)

        monkeypatch.setattr(hw_run.hw_scores, "stdout_output_tokens", track_scan)
        monkeypatch.setattr(hw_work_stats, "LOG_BUDGET", 0)
        with Path(os.environ["HW_RUN_ROSTER"]).open("a", encoding="utf-8") as roster:
            roster.write("\nscoring: {}\n")
        fake(env, "pi", """
            echo '{"type":"turn_start"}'
            echo '{"type":"turn_end","message":{"role":"assistant","api":"openai-completions","stopReason":"stop","usage":{"input":20,"cacheRead":6,"cacheWrite":3,"output":10,"reasoning":4,"totalTokens":39}}}'
            echo '{"type":"message_end","message":{"role":"assistant","model":"glm-5.3-flash","thinkingLevel":"high","content":[{"type":"text","text":"synthetic-answer"}]}}'
            echo '{"type":"agent_end"}'
        """)
        result = hw_run.run_task("glm-pi", "hi", task_id="capture-test", owner="pi:test", timeout_s=10)
        assert result["status"] == "ok"
        folder = Path(result["job_dir"])
        assert scans == [folder]
        capture = read(folder, "result.json")["native_usage"]
        assert capture == {"version": 1, "partial": False,
                           "totals": {"input": 20, "cache_read": 6, "cache_write": 3,
                                      "output": 10, "reasoning_in_output": 4, "total": 39}}
        score = next(row for row in hw_run.hw_scores.read_records() if row["job_id"] == result["job_id"])
        assert (score["tokens_source"], score["tokens"]) == ("reported", 14)  # legacy interpretation
        (folder / "stdout.txt").unlink()
        (folder / "command.json").unlink()
        capsys.readouterr()
        assert hw_run.main(["stats", "--report", "--accepted-work", "--json"]) == 0
        section = json.loads(capsys.readouterr().out)["accepted_work"]
        assert section["accepted"] is None
        task = next(task for task in section["tasks"] if task["task_id"] == "capture-test")
        assert task["usage"]["complete_attempts"] == 1
        assert task["usage"]["measured"]["total"] == 39
        assert not section["coverage"]["stdout_budget_exhausted"]

    def test_legacy_score_survives_native_usage_failure_through_cli(self, env, monkeypatch, capsys):
        def fail(*args):
            raise RuntimeError("no native telemetry")

        monkeypatch.setattr(hw_run.hw_scores, "collect_run_usage", fail)
        fake(env, "pi", """
            echo '{"type":"turn_end","message":{"role":"assistant","usage":{"output":17}}}'
            echo '{"type":"message_end","message":{"role":"assistant","model":"glm-5.3-flash","thinkingLevel":"high","content":[{"type":"text","text":"synthetic-answer"}]}}'
            echo '{"type":"agent_end"}'
        """)
        code = hw_run.main(["task", "--agent", "glm-pi", "--timeout", "10", "--json", "review it"])
        printed = capsys.readouterr()
        result = json.loads(printed.out)
        assert code == 0 and result["status"] == "ok" and result["native_usage"] is None
        assert "расход не измерен (RuntimeError)" in printed.err
        score = next(row for row in hw_run.hw_scores.read_records() if row["job_id"] == result["job_id"])
        assert (score["tokens_source"], score["tokens"]) == ("reported", 17)

    def test_pem_in_oversized_stderr_never_reaches_the_event(self, env, monkeypatch):
        """Сторож возврата Codex: поток за лимитом чтения не читается вовсе, поэтому PEM,
        отрезанный лимитом (заголовок остался в непрочитанной голове), не может дойти до
        события без маскирования. Образец большого stderr в журнале обязан быть пустым.
        Лимит снижен: поведение то же, что при реальных 50 МБ, без записи гигантского файла."""
        monkeypatch.setattr(hw_run.hw_scores, "STDOUT_LIMIT_BYTES", 256)
        fake(
            env,
            "pi",
            """
            python3 -c "import sys; sys.stderr.buffer.write(b'-----BEGIN PRIV'+b'ATE KEY-----\\n'+b'sensitivepart'*40+b'\\n-----END PRIV'+b'ATE KEY-----\\n')"
            exit 3
        """,
        )
        result = hw_run.run_task("glm-pi", "hi", timeout_s=30, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "incomplete"
        assert result["stderr_tail"] == ""
        events_path = Path(os.environ["XDG_STATE_HOME"]) / "hw-run" / "events" / "events.jsonl"
        if events_path.exists():
            assert "sensitivepart" not in events_path.read_text(encoding="utf-8")

    def test_two_opencode_sessions_across_oversized_stdout_no_interrupt(self, env, tmp_path, monkeypatch):
        """Сторож возврата Codex: чужой sessionID в начале и свой в конце stdout за лимитом
        чтения. Чтение хвоста увидело бы только свой id и остановило бы сессию, хотя защита
        от остановки чужой (два разных id — служба не трогается) обязана сработать. Поток
        за лимитом не читается: остановка не запрашивается ни разу."""
        monkeypatch.setattr(hw_run.hw_scores, "STDOUT_LIMIT_BYTES", 256)
        marker = tmp_path / "opencode-interrupt.marker"
        body = """
            if [ "$1" = api ]; then echo '{"interrupted":true}' > __MARKER__; exit 0; fi
            echo '{"sessionID":"ses_foreign"}'
            python3 -c "import sys; sys.stdout.buffer.write(b'x'*512)"
            echo
            echo '{"type":"text","part":{"text":"boom","sessionID":"ses_own"}}'
            exit 1
        """.replace("__MARKER__", str(marker))
        fake(env, "opencode2", body)
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env,
                                 timeout_s=30, start_timeout_s=5)
        assert result["status"] == "failed"
        assert not marker.exists()

    def test_agy_success_with_empty_response_is_timeout_partial(self, env):
        fake(
            env,
            "agy",
            """
            echo '{"status":"SUCCESS","response":"","num_turns":1}'
            echo '[agy] print timeout after 1s with turn in progress; returning partial output' >&2
        """,
        )
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "timeout_partial"

    def test_cursor_usage_limit_is_classified(self, env):
        fake(
            env,
            "cursor-agent",
            """
            echo "ActionRequiredError: You're out of usage. Switch to Auto" >&2
            exit 1
        """,
        )
        result = hw_run.run_task("grok", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "limit"

    def test_cursor_success(self, env):
        fake_cursor(env, "Grok 4.7 256K High")
        result = hw_run.run_task("grok", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["answer"] == "ok"
        assert result["reported_model"] == "Grok 4.7 256K High"
        assert result["resolved_model_id"] == "grok-4.7-high"

    def test_opencode2_text_parts_are_the_answer(self, env):
        fake_opencode2(env, OC_TEXT, export=export_json(variant="low"))
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env, effort="low", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["answer"] == "ok"
        assert result["session_id"] == "ses_1"

    OC_TWO_MESSAGES = """
echo '{"type":"text","part":{"text":"part one","sessionID":"ses_1","messageID":"msg_1"}}'
echo '{"type":"step_finish","part":{"reason":"tool-calls"}}'
echo '{"type":"text","part":{"text":"part two","sessionID":"ses_1","messageID":"msg_2"}}'
echo '{"type":"step_finish","part":{"reason":"stop"}}'
"""

    def test_opencode2_report_over_several_messages_is_kept_whole(self, env):
        """REVIEW_LAST_MESSAGE: only a review keeps the last message; a report keeps all text."""
        fake_opencode2(env, self.OC_TWO_MESSAGES, export=export_json(variant="low"))
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env, effort="low",
                                 timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["answer"] == "part onepart two"
        assert "last_message_answer" not in read(Path(result["job_dir"]), "result.json")

    def test_workdir_named_like_an_auth_file_value_stays_intact(self, env, tmp_path, monkeypatch):
        """Решение владельца, вариант Б (30.11): маскирования квитанции по значениям учётных файлов нет.
        Рабочая папка с именем из вымышленного auth.json (demo-project) доезжает до request.json и
        result.json без изменений, и занятость папки видна (_busy_task_or_folder). На prev-rev
        result.json нёс [REDACTED] вместо папки; request.json и занятость — регресс-страж
        против возврата маски."""
        auth = Path(os.environ["HOME"]) / ".local" / "share" / "opencode" / "auth.json"
        auth.parent.mkdir(parents=True)
        auth.write_text(json.dumps({"project": "demo-project"}), encoding="utf-8")
        workdir = tmp_path / "demo-project"
        workdir.mkdir()
        fake_opencode2(env, OC_TEXT, export=export_json(variant="low"))
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=workdir,
                                 effort="low", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["workdir"] == str(workdir)
        request = read(Path(result["job_dir"]), "request.json")
        assert request["workdir"] == str(workdir)
        receipt = read(Path(result["job_dir"]), "result.json")
        assert receipt["workdir"] == str(workdir)  # на prev-rev здесь был [REDACTED]
        assert "[REDACTED]" not in json.dumps(receipt)
        holder = Path(os.environ["HW_RUN_JOBS"]) / "job-holder"
        holder.mkdir(parents=True, exist_ok=True)
        (holder / "status.json").write_text(json.dumps(
            {"state": "running", "pid": 9101, "pid_start": 0, "runner_pid": 9101, "runner_start": 0}))
        (holder / "request.json").write_text(json.dumps(
            {"agent": "glm-5.3", "task_mode": "implementation", "workdir": str(workdir)}))
        monkeypatch.setattr(hw_run, "process_alive", lambda pid, *a, **k: pid == 9101)
        busy = hw_run._busy_task_or_folder(task_id=None, owner="alice", task_mode="implementation",
                                           workdir=workdir)
        assert busy and busy["error"] == "папка занята идущим заданием" and busy["job_id"] == "job-holder"
        assert "alice:demo" not in json.dumps(busy)  # в отказе нет ни промпта, ни env


class TestStatus:
    def test_running_job_with_dead_pid_is_reported_lost(self, env, tmp_path):
        job = tmp_path / "jobs" / "job-x"
        job.mkdir(parents=True)
        (job / "status.json").write_text(json.dumps({"state": "running", "pid": 999999999}))
        assert hw_run.job_status(job)["state"] == "lost"

    def test_list_shows_every_job(self, env):
        fake(
            env,
            "pi",
            """
            echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"ok"}]}}'
            echo '{"type":"agent_end"}'
        """,
        )
        hw_run.run_task("glm-pi", "a", timeout_s=5, start_timeout_s=3)
        hw_run.run_task("glm-pi", "b", timeout_s=5, start_timeout_s=3)
        assert len(hw_run.list_jobs()) == 2


class TestReview:
    def test_agy_silent_until_the_end_is_not_no_start(self, env):
        fake(
            env,
            "agy",
            """
            sleep 2
            echo '{"status":"SUCCESS","response":"ok","conversation_id":"c1"}'
        """,
        )
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=1)
        assert result["status"] == "ok"

    def test_timeout_kills_grandchild_that_ignores_sigterm(self, env, tmp_path):
        marker = tmp_path / "grandchild.pid"
        fake(
            env,
            "pi",
            f"""
            echo '{{"type":"session","id":"s1"}}'
            bash -c 'trap "" TERM; echo $$ > {marker}; sleep 120' &
            sleep 120
        """,
        )
        result = hw_run.run_task("glm-pi", "hi", timeout_s=2, start_timeout_s=1)
        assert result["reason"] == "timeout"
        assert not _dies_soon(int(marker.read_text()), within_s=30)

    def test_kill_group_reaches_members_after_leader_exited(self, env, tmp_path):
        import subprocess

        marker = tmp_path / "orphan.pid"
        inner = f"trap '' TERM; echo \\$\\$ > {marker}; sleep 120"
        leader = subprocess.Popen(
            ["bash", "-c", f'bash -c "{inner}" & sleep 0.3'], start_new_session=True
        )
        started = hw_run.start_ticks(leader.pid)
        assert started is not None
        leader.wait(timeout=5)
        orphan = int(marker.read_text())
        assert hw_run.pid_alive(orphan)
        hw_run.kill_group(leader.pid, expect_start=started)
        assert not _dies_soon(orphan, within_s=30)

    def test_cancel_stops_running_job_and_result_says_cancelled(self, env):
        import threading

        fake(
            env,
            "pi",
            """
            echo '{"type":"session","id":"s1"}'
            sleep 30
        """,
        )
        box = {}
        worker = threading.Thread(
            target=lambda: box.update(
                r=hw_run.run_task("glm-pi", "hi", timeout_s=20, start_timeout_s=5)
            )
        )
        worker.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not hw_run.list_jobs():
            time.sleep(0.05)
        job = hw_run.jobs_root() / hw_run.list_jobs()[0]["job_id"]
        hw_run.cancel_job(job)
        worker.join(timeout=10)
        assert box["r"]["reason"] == "cancelled"
        assert read(job, "status.json")["state"] == "cancelled"

    def test_cancel_kills_process_group_including_grandchild(self, env, tmp_path):
        marker = tmp_path / "grandchild.pid"
        leader_marker = tmp_path / "leader.pid"
        fake(
            env,
            "pi",
            f"""
            echo $$ > {leader_marker}.tmp; mv {leader_marker}.tmp {leader_marker}
            echo '{{"type":"session","id":"s1"}}'
            bash -c 'trap "" TERM; echo $$ > {marker}.tmp; mv {marker}.tmp {marker}; exec sleep 30' &
            wait
        """,
        )
        box = {}
        worker = threading.Thread(
            target=lambda: box.update(r=hw_run.run_task("glm-pi", "hi", timeout_s=20, start_timeout_s=5)),
            daemon=True,
        )
        worker.start()
        pgid = None
        grandchild = None
        job = None
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                jobs = hw_run.list_jobs()
                if jobs and jobs[0].get("pid"):
                    job = hw_run.jobs_root() / jobs[0]["job_id"]
                if leader_marker.exists():
                    pgid = int(leader_marker.read_text().strip())
                if marker.exists():
                    value = marker.read_text().strip()
                    if value.isascii() and value.isdecimal() and int(value) > 0:
                        grandchild = int(value)
                if grandchild is not None and pgid is not None and job is not None:
                    break
                time.sleep(0.05)
            assert grandchild is not None, "fake grandchild did not publish a valid PID"
            assert pgid is not None, "fake leader did not publish its PID"
            assert job is not None, "job did not publish its PID"
            assert os.getpgid(grandchild) == pgid
            started = time.monotonic()
            hw_run.cancel_job(job)
            deadline = started + 5
            worker.join(timeout=max(0, deadline - time.monotonic()))
            live = ["group was not checked before the deadline"]
            while time.monotonic() < deadline:
                processes = subprocess.check_output(["ps", "-eo", "pgid=,stat="], text=True)
                live = [line for line in processes.splitlines() if (fields := line.split())
                        and int(fields[0]) == pgid and not fields[1].startswith("Z")]
                if not live and not hw_run.pid_alive(grandchild) and not hw_run.pid_alive(pgid):
                    break
                time.sleep(0.05)
            assert not worker.is_alive()
            assert not live
            assert not hw_run.pid_alive(grandchild)
            assert not hw_run.pid_alive(pgid)
            assert time.monotonic() - started <= 5
            assert read(job, "status.json")["state"] == "cancelled"
            assert read(job, "result.json")["reason"] == "cancelled"
            assert box["r"]["reason"] == "cancelled"
        finally:
            def stop_group(group: int) -> bool:
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                until = time.monotonic() + 5
                while time.monotonic() < until:
                    processes = subprocess.check_output(["ps", "-eo", "pgid=,stat="], text=True)
                    if not [line for line in processes.splitlines() if (fields := line.split())
                            and int(fields[0]) == group and not fields[1].startswith("Z")]:
                        return True
                    time.sleep(0.05)
                return False

            def published_group() -> int | None:
                if leader_marker.exists():
                    value = leader_marker.read_text().strip()
                    if value.isascii() and value.isdecimal() and int(value) > 0:
                        return int(value)
                return None

            group_stopped = True
            deadline = time.monotonic() + 25
            while pgid is None and worker.is_alive() and time.monotonic() < deadline:
                pgid = published_group()
                time.sleep(0.05)
            pgid = pgid or published_group()
            if pgid is not None:
                group_stopped = stop_group(pgid)
            worker.join(timeout=25)
            # Лидер мог опубликовать PID, пока ждали поток запуска: убираем и эту группу.
            late = published_group()
            if late is not None and late != pgid:
                group_stopped = stop_group(late) and group_stopped
            assert not worker.is_alive(), "runner thread survived cleanup"
            assert group_stopped, "test process group survived cleanup"

    def test_missing_executable_is_recorded_not_raised(self, env, monkeypatch):
        monkeypatch.setenv("PATH", str(env))
        result = hw_run.run_task("glm-pi", "hi", timeout_s=5, start_timeout_s=3)
        assert result["status"] == "failed" and result["reason"] == "launch_error"
        assert read(Path(result["job_dir"]), "status.json")["state"] == "failed"

    def test_opencode2_error_after_text_is_failure(self, env):
        fake_opencode2(
            env,
            """
            echo '{"type":"text","part":{"text":"partial"}}'
            echo '{"type":"error","error":{"name":"APIError","data":{"message":"boom"}}}'
        """,
        )
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env, timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed"

    def test_word_quota_in_answer_does_not_become_limit(self, env):
        fake(
            env,
            "pi",
            """
            echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"the quota is"}]}}'
        """,
        )
        result = hw_run.run_task("glm-pi", "hi", timeout_s=5, start_timeout_s=3)
        assert result["reason"] == "incomplete"

    def test_running_job_with_dead_runner_is_lost_and_orphan_stopped(self, env, tmp_path):
        import subprocess

        orphan = subprocess.Popen(["sleep", "30"], start_new_session=True)
        job = tmp_path / "jobs" / "job-y"
        job.mkdir(parents=True)
        (job / "status.json").write_text(
            json.dumps({"state": "running", "pid": orphan.pid, "pid_start": hw_run.start_ticks(orphan.pid), "runner_pid": 999999999})
        )
        assert hw_run.job_status(job)["state"] == "lost"
        assert orphan.wait(timeout=5) is not None

    def test_kill_group_never_touches_own_group(self, env):
        hw_run.kill_group(os.getpgrp())
        assert hw_run.pid_alive(os.getpid())

    def test_concurrent_status_writes_never_crash(self, env, tmp_path):
        import threading

        path = tmp_path / "s.json"
        errors = []

        def spin():
            try:
                for i in range(200):
                    hw_run.write_json(path, {"i": i})
            except OSError as exc:
                errors.append(exc)

        threads = [threading.Thread(target=spin) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []


class TestMain:
    def test_failed_task_exits_one_and_result_of_failed_job_exits_one(self, env, capsys):
        fake(env, "pi", """echo '{"type":"session","id":"s1"}'\n""")
        assert hw_run.main(["task", "--agent", "glm-pi", "--timeout", "5", "hi"]) == 1
        job_id = json.loads(capsys.readouterr().out)["job_id"]
        assert hw_run.main(["result", job_id]) == 1
        assert hw_run.main(["status", job_id]) == 0

    def test_unknown_agent_is_refused_with_exit_two(self, env):
        assert hw_run.main(["task", "--agent", "nope", "hi"]) == 2


def _argv_model(agent_id: str, **kwargs) -> str:
    argv = hw_run.build_argv(agent_id, "hi", **kwargs)
    return argv[argv.index("--model") + 1]


class TestRound2:
    """Defects found by live probes and timing on 25.10."""


    def test_agy_effort_switches_the_model_suffix(self, env):
        argv = hw_run.build_argv("agy", "hi", effort="low")
        assert argv[argv.index("--model") + 1].endswith("-low")
        assert "--effort" not in argv

    def test_agy_effort_outside_model_levels_is_refused(self, env):
        with pytest.raises(hw_run.HwRunError, match="effort"):
            hw_run.build_argv("agy", "hi", effort="xhigh")

    def test_opencode2_effort_rides_on_the_model_as_hash_variant(self, env):
        argv = hw_run.build_argv("glm-5.3", "hi", effort="low")
        assert argv[argv.index("-m") + 1] == "zai-coding-plan/glm-5.3#low"
        assert "--variant" not in argv

    def test_cursor_effort_switches_the_model_suffix(self, env):
        assert _argv_model("grok", effort="low").endswith("-low")

    def test_agy_headless_permission_denial_is_named(self, env):
        fake(
            env,
            "agy",
            """
            echo '{"status":"SUCCESS","response":""}'
            echo 'jetski: no output produced — a tool required the "write_file" permission that headless mode cannot prompt for, so it was auto-denied.' >&2
        """,
        )
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "permission_denied"

    def test_agy_answer_survives_a_denied_tool_and_denial_is_noted(self, env):
        fake(
            env,
            "agy",
            """
            echo '{"status":"SUCCESS","response":"verdict: fine","conversation_id":"c1"}'
            echo 'a tool required the "command" permission that headless mode cannot prompt for, so it was auto-denied.' >&2
        """,
        )
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["answer"] == "verdict: fine"
        assert result["notes"] == ["permission_denied"]

    def test_unreadable_session_export_fails_the_job_as_model_unverified(self, env, monkeypatch):
        monkeypatch.setattr(hw_run, "PROOF_TIMEOUT_S", 1)
        fake(
            env,
            "opencode2",
            """
            if [ "$1" = debug ]; then echo '%s'; exit 0; fi
            if [ "$1" = session ]; then sleep 5; exit 0; fi
            echo '{"type":"text","part":{"text":"ok","sessionID":"ses_1"}}'
            echo '{"type":"step_finish","part":{"reason":"stop"}}'
        """ % agents_json(),
        )
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env, timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"
        assert result["answer"] == "ok"  # the output stays in the receipt
        assert read(Path(result["job_dir"]), "status.json")["state"] == "failed"

    def test_model_proof_tolerates_text_after_the_export_json(self, env):
        fake_opencode2(env, OC_TEXT, export=export_json(variant="high") + "\nExported session ses_1")
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env, timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok"
        assert result["runtime_proof"]["observed_model"] == "zai-coding-plan/glm-5.3"

    def test_agy_invalid_model_selection_is_model_error(self, env):
        fake(
            env,
            "agy",
            """
            echo '{"status":"ERROR","response":"","error":"invalid model selection (--model x): conflicts"}'
            echo 'error: invalid model selection' >&2
            exit 1
        """,
        )
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["reason"] == "model"

    def test_opencode2_child_does_not_get_policy_disabling_env(self, env):
        fake_opencode2(
            env,
            """
            v="native:$OPENCODE_DISABLE_PROJECT_CONFIG$OPENCODE_DISABLE_CLAUDE_CODE$OPENCODE_DISABLE_MODELS_FETCH"
            echo "{\\"type\\":\\"text\\",\\"part\\":{\\"text\\":\\"$v\\"}}"
            echo '{"type":"step_finish","part":{"reason":"stop"}}'
        """,
        )
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env, timeout_s=10, start_timeout_s=5)
        assert result["answer"] == "native:"
        assert "OPENCODE_DISABLE_PROJECT_CONFIG" not in os.environ
        command = read(Path(result["job_dir"]), "command.json")
        assert "OPENCODE_DISABLE_PROJECT_CONFIG" not in command["env"]

    def test_opencode2_model_proof_reads_session_export(self, env):
        fake_opencode2(env, OC_TEXT, export=export_json(variant="low"))
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env, effort="low", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok"
        assert result["runtime_proof"]["observed_model"] == "zai-coding-plan/glm-5.3"
        assert result["observed_effort"] == "low" and result["effort_match"] is True



def _agy_db(tmp_path: Path, table: str, blob: bytes) -> Path:
    import sqlite3

    db_dir = tmp_path / "agy-db"
    db_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_dir / "c1.db")
    con.execute(f"create table {table} (idx integer, data blob)")
    con.execute(f"insert into {table} values (1, ?)", (blob,))
    con.commit()
    con.close()
    return db_dir


class TestRound3:
    """Live read/shell probes and the second Codex review, 25.10."""

    def test_child_pwd_is_the_job_cwd_not_the_parents(self, env, monkeypatch):
        monkeypatch.setenv("PWD", "/somewhere/else")
        # Python, not bash: bash repairs $PWD at start-up, the real (bun) CLI trusts it.
        script = env / "opencode2"
        script.write_text(
            "#!/usr/bin/env python3\nimport json, os, sys\n"
            "if sys.argv[1] == 'debug':\n"
            f"    print({agents_json()!r}); sys.exit(0)\n"
            "if sys.argv[1] == 'session':\n"
            f"    print({export_json(variant='high')!r}); sys.exit(0)\n"
            "print(json.dumps({'type': 'text', 'part': {'text': os.environ.get('PWD')}}))\n"
            "print(json.dumps({'type': 'step_finish', 'part': {'reason': 'stop'}}))\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env, timeout_s=10, start_timeout_s=5)
        assert result["answer"] == str(env)

    def test_every_job_shares_one_stable_cwd_so_the_prompt_cache_hits(self, env):
        fake(
            env,
            "pi",
            """
            echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"ok"}]}}'
            echo '{"type":"agent_end"}'
        """,
        )
        first = hw_run.run_task("glm-pi", "a", timeout_s=5, start_timeout_s=3)
        second = hw_run.run_task("glm-pi", "b", timeout_s=5, start_timeout_s=3)
        cwds = {read(Path(r["job_dir"]), "command.json")["cwd"] for r in (first, second)}
        assert cwds == {str(Path.cwd())}

    def test_without_workdir_the_task_runs_in_the_callers_cwd_in_any_repo(self, env, tmp_path, monkeypatch):
        fake(
            env,
            "pi",
            """
            echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"ok"}]}}'
            echo '{"type":"agent_end"}'
        """,
        )
        repo = tmp_path / "some repo"
        repo.mkdir()
        monkeypatch.chdir(repo)
        result = hw_run.run_task("glm-pi", "a", timeout_s=5, start_timeout_s=3)
        assert result["workdir"] == str(repo)
        assert read(Path(result["job_dir"]), "command.json")["cwd"] == str(repo)
        assert len(hw_run.list_jobs()) == 1  # a jobs/_workspace folder is not mistaken for a job

    def test_a_vanished_cwd_falls_back_to_the_shared_workspace(self, env, tmp_path, monkeypatch):
        gone = tmp_path / "gone"
        gone.mkdir()
        monkeypatch.chdir(gone)
        gone.rmdir()
        assert hw_run.default_workdir() == hw_run.workspace_dir()

    def test_no_wrapper_permission_overlay_is_set_for_any_adapter(self):
        assert not hw_run.ADAPTER_ENV

    def test_status_of_job_with_dead_leader_stops_surviving_members(self, env, tmp_path):
        import subprocess

        marker = tmp_path / "orphan.pid"
        inner = f"trap '' TERM; echo \\$\\$ > {marker}; sleep 30"
        leader = subprocess.Popen(
            ["bash", "-c", f'bash -c "{inner}" & sleep 0.3'], start_new_session=True
        )
        started = hw_run.start_ticks(leader.pid)
        assert started is not None
        leader.wait(timeout=5)
        job = tmp_path / "jobs" / "job-z"
        job.mkdir(parents=True)
        (job / "status.json").write_text(json.dumps({"state": "running", "pid": leader.pid, "pid_start": started}))
        assert hw_run.cancel_job(job)["state"] == "lost"
        assert not _dies_soon(int(marker.read_text()))

    def test_kill_refuses_a_pid_that_was_reused_by_another_process(self, env, tmp_path):
        import subprocess

        stranger = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            hw_run.kill_group(stranger.pid, expect_start=1)
            assert hw_run.pid_alive(stranger.pid)
        finally:
            stranger.kill()

    def test_odd_export_shape_is_unverified_not_a_crash(self, env):
        fake_opencode2(env, OC_TEXT, export='{"messages":[1]}')
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env, timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"
        assert "error" in result["runtime_proof"]

    def test_agy_proof_ignores_model_name_quoted_in_conversation_steps(
        self, env, tmp_path, monkeypatch
    ):
        model = _argv_model("agy")
        monkeypatch.setenv(
            "HW_RUN_AGY_DB_DIR", str(_agy_db(tmp_path, "steps", b"\x01" + model.encode() + b"\xf2"))
        )
        fake(env, "agy", """echo '{"status":"SUCCESS","response":"ok","conversation_id":"c1"}'\n""")
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"
        assert result["runtime_proof"]["model_match"] is False

    def test_agy_proof_does_not_match_a_longer_model_name(self, env, tmp_path, monkeypatch):
        model = _argv_model("agy")
        blob = b"\x01" + model.encode() + b"-preview\xf2"
        monkeypatch.setenv("HW_RUN_AGY_DB_DIR", str(_agy_db(tmp_path, "gen_metadata", blob)))
        fake(env, "agy", """echo '{"status":"SUCCESS","response":"ok","conversation_id":"c1"}'\n""")
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"
        assert result["runtime_proof"]["model_match"] is False

    def test_opencode2_text_after_a_tool_step_is_a_complete_answer(self, env):
        fake_opencode2(
            env,
            """
            echo '{"type":"tool_use","part":{"tool":"read","state":{"status":"completed"}}}'
            echo '{"type":"step_finish","part":{"reason":"tool-calls"}}'
            echo '{"type":"text","part":{"text":"TOKEN-1","sessionID":"ses_2"}}'
        """,
            export=export_json("opencode/deepseek-v4.1-flash-free", session="ses_2"),
        )
        result = hw_run.run_task("zen-deepseek", "hi", task_mode="implementation", workdir=env, timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["answer"] == "TOKEN-1"

    def test_escaped_answer_text_is_not_evidence_of_a_limit(self, env):
        fake(
            env,
            "pi",
            """
            echo '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"line one\\nyour quota \\"is\\" fine"}]}}'
        """,
        )
        result = hw_run.run_task("glm-pi", "hi", timeout_s=5, start_timeout_s=3)
        assert result["reason"] == "incomplete"


class TestRound4:
    """Live 25.10: pi events carry message.thinkingLevel, but the proof showed only the model."""



def _pi_answer(text: str, *, escape_quotes: bool) -> str:
    """Один ответ fake pi и конец запуска. thinkingLevel читается из --thinking.
    escape_quotes: кавычки в JSON экранируются для bash; иначе ответ не должен их содержать
    (бэктики в тексте доходят до classify как напечатанные)."""
    # без закрывающей '}' — уровень дописывается в bash перед ней
    body = json.dumps({"role": "assistant", "model": "glm-5.3-flash",
                       "content": [{"type": "text", "text": text}]}, ensure_ascii=False)[:-1]
    if escape_quotes:
        body = body.replace("'", "'\\''")
    else:
        assert "'" not in body  # одинарная кавычка в ответе сломала бы echo; в тестах их нет
    return (
        'p=""; th=""; lvl=""\n'
        'for a in "$@"; do if [ "$p" = "--thinking" ]; then th="$a"; fi; p="$a"; done\n'
        '[ -n "$th" ] && lvl=\',"thinkingLevel":"\'"$th"\'"\'\n'
        f"body='{body}'\n"
        'echo \'{"type":"message_end","message":\'"$body$lvl"\'}}\'\n'
        'echo \'{"type":"agent_end"}\'\n'
    )


def _pi_says(text: str) -> str:
    """Fake pi: один ответ и конец запуска. thinkingLevel — из --thinking этого запуска."""
    return _pi_answer(text, escape_quotes=True)


def _pi_says_raw(text: str) -> str:
    """Fake pi для ответов с бэктиками: та же сборка, без экранирования кавычек."""
    return _pi_answer(text, escape_quotes=False)


def _pi_tool(name: str, args: dict, *, is_error: bool = False, text: str = "") -> str:
    call = f"call-{name}-{args.get('path', '')}"
    start = {"type": "tool_execution_start", "toolCallId": call, "toolName": name, "args": args}
    end = {"type": "tool_execution_end", "toolCallId": call, "toolName": name, "isError": is_error}
    end["result"] = {"content": [{"type": "text", "text": text}]}
    return f"echo {json.dumps(json.dumps(start))}\necho {json.dumps(json.dumps(end))}\n"


class TestAudit1740:
    """HW-RUN-AUDIT-20261025-1740: A01 empty success, A02 parser crash, A04 leader-exit leak."""

    def test_pi_agent_end_without_an_assistant_answer_is_not_success(self, env):
        fake(env, "pi", 'echo \'{"type":"agent_end"}\'\n')
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "empty_answer"

    def test_malformed_event_shape_is_a_failed_result_not_a_crash(self, env):
        fake(env, "agy", """echo '{"status":"SUCCESS","response":{"text":"ok"}}'\n""")
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "protocol_error"
        assert (Path(result["job_dir"]) / "result.json").exists()

    def test_child_left_by_a_normally_exiting_leader_is_stopped(self, env, tmp_path):
        marker = tmp_path / "child.pid"
        fake(env, "pi", f"sleep 30 &\necho $! > {marker}\n" + _pi_says("ok"))
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok"
        assert not _dies_soon(int(marker.read_text()))

    def test_leader_exit_cleanup_leaves_an_unrelated_process_alive(self, env, tmp_path):
        sentinel = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            marker = tmp_path / "child.pid"
            fake(env, "pi", f"sleep 30 &\necho $! > {marker}\n" + _pi_says("ok"))
            assert hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)["status"] == "ok"
            assert not _dies_soon(int(marker.read_text()))
            assert sentinel.poll() is None
        finally:
            sentinel.kill()
            sentinel.wait()


class TestAudit1740Lifecycle:
    """HWR-A03 lost job has no result; HWR-A05 cancel can race the final write."""

    def _lost_job(self, tmp_path: Path) -> Path:
        job = tmp_path / "jobs" / "job-lost"
        job.mkdir(parents=True)
        (job / "status.json").write_text(
            json.dumps({"state": "running", "pid": 999999999, "runner_pid": 999999998})
        )
        (job / "stderr.txt").write_text("boom\n")
        return job

    def test_result_of_a_lost_job_is_a_terminal_failure_and_stays_stable(
        self, env, tmp_path, capsys
    ):
        job = self._lost_job(tmp_path)
        assert hw_run.main(["result", job.name]) == 1
        first = json.loads(capsys.readouterr().out)
        assert first["status"] == "failed" and first["reason"] == "process_gone"
        assert read(job, "result.json") == first
        assert hw_run.main(["result", job.name]) == 1
        assert json.loads(capsys.readouterr().out) == first

    def test_status_poll_of_a_lost_job_also_writes_its_result(self, env, tmp_path):
        job = self._lost_job(tmp_path)
        assert hw_run.job_status(job)["state"] == "lost"
        assert read(job, "result.json")["reason"] == "process_gone"

    def test_result_of_a_running_job_says_running_instead_of_crashing(self, env, tmp_path, capsys):
        job = tmp_path / "jobs" / "job-live"
        job.mkdir(parents=True)
        status = {"state": "running", "pid": os.getpid(), "runner_pid": os.getpid()}
        (job / "status.json").write_text(json.dumps(status))
        assert hw_run.main(["result", job.name]) == 1
        assert json.loads(capsys.readouterr().out)["status"] == "running"

    def test_cancel_arriving_during_final_persistence_wins_everywhere(
        self, env, monkeypatch, capsys
    ):
        fake(env, "pi", _pi_says("ok"))
        real_verify = hw_run.verify_runtime

        def verify_then_cancel(*args):
            job = sorted(hw_run.jobs_root().glob("job-*"))[-1]
            hw_run.cancel_job(job)  # the owner cancels while the result is being finalised
            return real_verify(*args)

        monkeypatch.setattr(hw_run, "verify_runtime", verify_then_cancel)
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        job = Path(result["job_dir"])
        assert result["status"] == "failed" and result["reason"] == "cancelled"
        assert read(job, "result.json") == result
        assert read(job, "status.json")["state"] == "cancelled"
        status = read(job, "status.json")
        assert hw_run.cancel_job(job)["state"] == "cancelled"  # idempotent
        assert read(job, "result.json") == result and read(job, "status.json") == status
        assert hw_run.main(["result", job.name]) == 1
        assert json.loads(capsys.readouterr().out)["reason"] == "cancelled"

    @pytest.mark.parametrize("answer, alive", [("true", False), ("false", True)])
    def test_cancel_during_finalisation_keeps_the_failed_stop(self, env, monkeypatch, answer, alive):
        """#527: клиент упал сам, остановка не подтверждена, отмена пришла позже — сессия всё ещё может писать."""
        fake(env, "opencode2", """
            if [ "$1" = api ]; then echo '{"interrupted":__ANSWER__}'; exit 0; fi
            echo '{"sessionID":"ses_al1ve"}'
            exit 3
        """.replace("__ANSWER__", answer))
        original = hw_run._interrupt_opencode2

        def stop_then_cancel(*args):
            failure = original(*args)
            hw_run.cancel_job(next(Path(os.environ["HW_RUN_JOBS"]).glob("job-*")))
            return failure

        monkeypatch.setattr(hw_run, "_interrupt_opencode2", stop_then_cancel)
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env,
                                 timeout_s=20, start_timeout_s=5)
        assert result["reason"] == "cancelled"
        assert read(Path(result["job_dir"]), "status.json").get("survivors_unverified", False) is alive

    def test_cancel_under_final_lock_removes_stalled_idle(self, env, monkeypatch):
        fake(env, "pi", _pi_says("ok"))
        def stalled(proc, *args, **kwargs):
            proc.wait(timeout=5)
            return "stalled", 1801
        monkeypatch.setattr(hw_run, "_supervise", stalled)
        calls = iter((False, True))
        monkeypatch.setattr(hw_run, "_cancelled", lambda job: next(calls))
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10)
        job = Path(result["job_dir"])
        assert result["reason"] == "cancelled"
        assert "idle_s" not in result
        assert "idle_s" not in read(job, "result.json")
        assert "idle_s" not in read(job, "status.json")

    def test_a_reused_runner_pid_does_not_keep_a_dead_job_running(self, env, tmp_path):
        # The runner died and its pid now belongs to someone else (here: this test process).
        job = tmp_path / "jobs" / "job-reused"
        job.mkdir(parents=True)
        status = {
            "state": "running",
            "pid": 999999999,
            "runner_pid": os.getpid(),
            "runner_start": hw_run.start_ticks(os.getpid()) + 1,
        }
        (job / "status.json").write_text(json.dumps(status))
        assert hw_run.job_status(job)["state"] == "lost"
        assert read(job, "result.json")["status"] == "failed"

    def test_crash_between_lost_status_and_its_result_is_repaired_on_the_next_read(
        self, env, tmp_path, monkeypatch, capsys
    ):
        # Review 25.10: status.json said lost, the process died before result.json was written,
        # and every later status/result returned early without a result.
        job = self._lost_job(tmp_path)
        real = hw_run._recovered_result

        def crash(job_dir, status):
            raise RuntimeError("runner killed between the two writes")

        monkeypatch.setattr(hw_run, "_recovered_result", crash)
        with pytest.raises(RuntimeError):
            hw_run.job_status(job)
        assert read(job, "status.json")["state"] == "lost"
        assert not (job / "result.json").exists()
        monkeypatch.setattr(hw_run, "_recovered_result", real)
        assert hw_run.main(["result", job.name]) == 1
        first = json.loads(capsys.readouterr().out)
        assert first["status"] == "failed" and first["reason"] == "process_gone"
        assert hw_run.main(["result", job.name]) == 1
        assert json.loads(capsys.readouterr().out) == first == read(job, "result.json")

    def test_crash_between_final_result_and_status_keeps_the_result_s_state(
        self, env, tmp_path, capsys
    ):
        # Mirror of the case above: result.json is written, the runner dies before status.json.
        job = self._lost_job(tmp_path)
        ok = {"job_id": job.name, "status": "ok", "reason": None, "answer": "fine"}
        (job / "result.json").write_text(json.dumps(ok))
        assert hw_run.job_status(job)["state"] == "done"
        assert hw_run.main(["result", job.name]) == 0
        # школа выправляется при чтении (ревью #665); сам файл квитанции не переписывается
        assert json.loads(capsys.readouterr().out) == {**ok, "school": "ub", "preset": "ub"}
        assert read(job, "result.json") == ok
        assert hw_run.job_status(job)["state"] == "done"

    def test_runner_start_time_is_recorded(self, env):
        fake(env, "pi", _pi_says("ok"))
        seen = {}
        real = hw_run._supervise

        def spy(proc, job, *args, **kwargs):
            seen.update(read(job, "status.json"))
            return real(proc, job, *args, **kwargs)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(hw_run, "_supervise", spy)
            hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert seen["runner_start"] == hw_run.start_ticks(os.getpid())


class TestPiSpeed:
    def test_pi_skips_template_and_theme_catalogues_but_keeps_skills(self, env):
        argv = hw_run.build_argv("glm-pi", "hi")
        assert {"--no-prompt-templates", "--no-themes"} <= set(argv)
        assert "--no-skills" not in argv








class TestRound5:
    """PI as the main agent (pi 1.1.0 docs: cli.md, json.md, security.md; 25.10)."""

    def test_pi_works_in_the_given_project_folder(self, env, tmp_path):
        project = tmp_path / "project"
        project.mkdir()
        fake(
            env,
            "pi",
            'printf \'{"type":"message_end","message":{"role":"assistant",'
            '"content":[{"type":"text","text":"%s|%s"}]}}\\n\' "$(pwd)" "$PWD"\n'
            'echo \'{"type":"agent_end"}\'\n',
        )
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5, workdir=project)
        assert result["answer"] == f"{project}|{project}"
        assert result["workdir"] == str(project)

    def test_missing_workdir_is_refused_before_launch(self, env, tmp_path):
        with pytest.raises(hw_run.HwRunError, match="workdir"):
            hw_run.run_task("glm-pi", "hi", workdir=tmp_path / "nope")


    def test_write_mode_needs_an_explicit_workdir(self, env):
        with pytest.raises(hw_run.HwRunError, match="workdir"):
            hw_run.run_task("glm-pi", "hi", write=True)


    def test_tool_calls_and_touched_files_are_in_the_result(self, env, tmp_path):
        fake(
            env,
            "pi",
            _pi_tool("read", {"path": "a.txt"})
            + _pi_tool("write", {"path": "b.txt", "content": "x"})
            + _pi_says("done"),
        )
        result = hw_run.run_task(
            "glm-pi", "hi", timeout_s=10, start_timeout_s=5, workdir=tmp_path, write=True
        )
        assert result["status"] == "ok"
        assert result["tools_used"] == {"read": 1, "write": 1}
        assert result["mode"] == "implementation"


    def test_the_result_names_the_requested_mode_not_a_restriction(self, env):
        fake(env, "pi", _pi_says("ok"))
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert result["mode"] == "review"
        assert "touched_files" not in result and "writes_outside_workdir" not in result

    def test_assistant_error_stop_reason_is_a_failure_with_its_cause(self, env):
        message = {
            "role": "assistant",
            "content": [],
            "stopReason": "error",
            "errorMessage": "429 rate limit reached",
        }
        fake(
            env,
            "pi",
            f"echo {json.dumps(json.dumps({'type': 'message_end', 'message': message}))}\n"
            'echo \'{"type":"agent_end"}\'\n',
        )
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        # «rate limit» в канале ошибки — предел частоты (rate_limited), не окно квоты.
        assert result["status"] == "failed" and result["reason"] == "rate_limited"

    def test_line_separator_inside_an_answer_does_not_split_the_event(self, env):
        fake(env, "pi", _pi_says("one two"))
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["answer"] == "one two"



class TestPiPositionalPrompt:
    """Codex 26.10: pi turns a positional argument starting with @ into a file to read and one
    starting with - into a flag, so a task text must never reach it that way."""

    @pytest.mark.parametrize("prompt", ["@/etc/os-release", "@secret.txt summarise", "--tools bash", "-p x"])
    def test_prompt_never_starts_with_at_or_dash(self, prompt):
        argv = hw_run.build_argv("glm-pi", prompt)
        assert not argv[-1].startswith(("@", "-"))
        assert prompt in argv[-1]

    def test_ordinary_prompt_is_unchanged(self):
        assert hw_run.build_argv("glm-pi", "hi")[-1] == "hi"


class TestHardening:
    """Defects found 26.10: effort on suffix-less models, hangs, launch errors, agy denial."""

    def test_composer_has_no_levels_so_an_explicit_effort_is_refused(self, env):
        # composer-2.5 has one fixed level: refusing is exact, "effort_ignored" was a silent miss
        with pytest.raises(hw_run.HwRunError, match="accepts no effort"):
            hw_run.build_argv("cursor-composer", "hi", effort="medium")
        argv = hw_run.build_argv("cursor-composer", "hi")
        assert argv[argv.index("--model") + 1] == "composer-2.5"

    def test_composer_unknown_effort_is_still_refused_without_echo(self, env):
        with pytest.raises(hw_run.HwRunError) as info:
            hw_run.build_argv("cursor-composer", "hi", effort="tok-SECRETVALUE")
        assert "tok-SECRETVALUE" not in str(info.value)

    def test_refusals_do_not_echo_option_values(self, env, tmp_path):
        with pytest.raises(hw_run.HwRunError) as info:
            hw_run.build_argv("sk-SECRETAGENT", "hi")
        assert "sk-SECRETAGENT" not in str(info.value)
        with pytest.raises(hw_run.HwRunError) as info:
            hw_run.run_task("glm-pi", "hi", workdir=tmp_path / "sk-SECRETDIR")
        assert "sk-SECRETDIR" not in str(info.value)

    def test_legacy_codex_entry_without_recipe_is_refused_as_no_block(self, env):
        # The program ban is gone (ADR 0004): a panel entry launched by codex simply has no hw-run recipe.
        with pytest.raises(hw_run.HwRunError, match="no hw_run block"):
            hw_run.build_argv("codex-worker", "hi")

    def test_exception_while_supervising_kills_the_agent_and_leaves_a_result(
        self, env, monkeypatch, tmp_path
    ):
        pidfile = tmp_path / "pid"
        fake(env, "pi", f"echo $$ > {pidfile}\nsleep 60\n")

        def boom(*_a, **_k):
            deadline = time.monotonic() + 3
            while not pidfile.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            raise RuntimeError("supervise broke")

        monkeypatch.setattr(hw_run, "_supervise", boom)
        result = hw_run.run_task("glm-pi", "hi", timeout_s=30, start_timeout_s=30)
        pid = int(pidfile.read_text())
        assert result["status"] == "failed" and result["reason"] == "internal_error"
        assert not _dies_soon(pid)
        assert read(Path(result["job_dir"]), "status.json")["state"] == "failed"

    def test_unreadable_status_file_does_not_stop_supervision(self, env):
        fake(env, "pi", "sleep 60\n")
        killed = {}

        def run():
            killed["r"] = hw_run.run_task("glm-pi", "hi", timeout_s=2, start_timeout_s=30)

        worker = threading.Thread(target=run)
        worker.start()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not hw_run.list_jobs():
            time.sleep(0.02)
        job = hw_run.jobs_root() / hw_run.list_jobs()[0]["job_id"]
        (job / "status.json").write_text("{not json", encoding="utf-8")
        worker.join(timeout=15)
        assert not worker.is_alive()
        assert killed["r"]["reason"] == "timeout"

    def test_timeout_kills_a_grandchild_that_ignores_sigterm(self, env, tmp_path):
        pidfile = tmp_path / "grandchild"
        fake(
            env,
            "pi",
            f"""
            bash -c 'trap "" TERM; echo $$ > {pidfile}; sleep 60' &
            trap "" TERM
            sleep 60
            """,
        )
        result = hw_run.run_task("glm-pi", "hi", timeout_s=1, start_timeout_s=30)
        assert result["reason"] == "timeout"
        assert not _dies_soon(int(pidfile.read_text()), within_s=4)

    def test_stdin_of_the_agent_is_dev_null(self, env, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        fake(env, "pi", "cat | wc -c > \"$PWD/stdin_bytes\"; echo '{\"type\":\"agent_end\"}'\n")
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert (Path(result["workdir"]) / "stdin_bytes").read_text().strip() == "0"

    def test_unwritable_jobs_dir_still_prints_a_failed_status_json(
        self, env, tmp_path, monkeypatch, capsys
    ):
        blocker = tmp_path / "file"
        blocker.write_text("x")
        monkeypatch.setenv("HW_RUN_JOBS", str(blocker / "jobs"))
        rc = hw_run.main(["task", "--agent", "glm-pi", "hi"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 1
        assert out["status"] == "failed" and out["reason"] == "launch_error"
        assert isinstance(out["elapsed_s"], float)

    def test_refusal_json_carries_elapsed(self, env, capsys):
        rc = hw_run.main(["task", "--agent", "nope", "hi"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 2 and out["status"] == "refused" and "elapsed_s" in out

    def test_status_json_has_duration_after_launch_error_and_normal_run(self, env, monkeypatch):
        fake(env, "pi", "echo '{\"type\":\"agent_end\"}'\n")
        ok = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert "duration_s" in read(Path(ok["job_dir"]), "status.json")
        monkeypatch.setenv("PATH", str(env))
        bad = hw_run.run_task("glm-pi", "hi", timeout_s=5, start_timeout_s=3)
        assert "duration_s" in read(Path(bad["job_dir"]), "status.json")

    def test_command_json_does_not_repeat_the_prompt(self, env):
        fake(env, "pi", "echo '{\"type\":\"agent_end\"}'\n")
        result = hw_run.run_task("glm-pi", "TOPSECRETPROMPT", timeout_s=10, start_timeout_s=5)
        job = Path(result["job_dir"])
        assert "TOPSECRETPROMPT" not in (job / "command.json").read_text(encoding="utf-8")
        assert read(job, "request.json")["prompt"] == "TOPSECRETPROMPT"

    def test_prompt_file_regular_file_is_used(self, env, tmp_path, capsys, monkeypatch):
        monkeypatch.chdir(tmp_path)
        fake(env, "pi", "echo \"$@\" > \"$PWD/argv\"; echo '{\"type\":\"agent_end\"}'\n")
        prompt = tmp_path / "p.txt"
        prompt.write_text("from-a-file", encoding="utf-8")
        hw_run.main(["task", "--agent", "glm-pi", "--prompt-file", str(prompt)])
        job = hw_run.jobs_root() / hw_run.list_jobs()[0]["job_id"]
        assert read(job, "request.json")["prompt"] == "from-a-file"

    def test_prompt_file_fifo_is_refused_without_hanging(self, env, tmp_path):
        fifo = tmp_path / "p.fifo"
        os.mkfifo(fifo)
        box = {}

        def run():
            try:
                hw_run.read_prompt_file(fifo)
            except hw_run.HwRunError as exc:
                box["err"] = exc

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout=3)
        if worker.is_alive():  # release a reader blocked on the fifo so the test can fail cleanly
            fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            os.close(fd)
            worker.join(timeout=2)
            pytest.fail("reading a fifo prompt blocked")
        assert "regular file" in str(box["err"])

    def test_prompt_file_symlink_directory_and_oversize_are_refused(self, env, tmp_path):
        target = tmp_path / "t.txt"
        target.write_text("x")
        link = tmp_path / "l.txt"
        link.symlink_to(target)
        for bad in (link, tmp_path):
            with pytest.raises(hw_run.HwRunError, match="regular file"):
                hw_run.read_prompt_file(bad)
        big = tmp_path / "big.txt"
        big.write_bytes(b"a" * (hw_run.MAX_PROMPT_BYTES + 1))
        with pytest.raises(hw_run.HwRunError, match="too big"):
            hw_run.read_prompt_file(big)


    def test_agy_denied_action_without_answer_is_permission_denied_from_the_body(self, env):
        fake(
            env,
            "agy",
            """echo '{"status":"SUCCESS","response":"","denied_actions":[{"action":"command"}]}'""",
        )
        result = hw_run.run_task("agy", "hi", timeout_s=20, start_timeout_s=5)
        assert result["reason"] == "permission_denied"
        assert result["denied_actions"] == ["command"]

    def test_agy_answer_after_a_denied_action_is_kept(self, env):
        fake(
            env,
            "agy",
            """echo '{"status":"SUCCESS","response":"pong","conversation_id":"c1","denied_actions":[{"action":"command"}]}'""",
        )
        result = hw_run.run_task("agy", "hi", timeout_s=20, start_timeout_s=5)
        assert result["status"] == "ok" and "permission_denied" in result["notes"]

    def test_early_launch_error_echoes_no_unvalidated_value_or_path(
        self, env, tmp_path, monkeypatch, capsys
    ):
        blocker = tmp_path / "blocker-SECRETPATH"
        blocker.write_text("x")
        monkeypatch.setenv("HW_RUN_JOBS", str(blocker / "jobs"))
        rc = hw_run.main(["task", "--agent", "sk-SECRETAGENT", "--effort", "tok-SECRETEFF", "hi"])
        refused = capsys.readouterr().out
        assert rc == 2 and "SECRET" not in refused
        rc = hw_run.main(["task", "--agent", "glm-pi", "hi"])
        failed = capsys.readouterr().out
        assert rc == 1 and "launch_error" in failed
        assert "SECRETPATH" not in failed and str(tmp_path) not in failed
        result = hw_run.run_task("glm-pi", "hi", timeout_s=5)
        assert "SECRETPATH" not in json.dumps(result) and str(tmp_path) not in json.dumps(result)

    def test_run_task_validates_identifiers_before_any_file_operation(self, env, tmp_path, monkeypatch):
        blocker = tmp_path / "file"
        blocker.write_text("x")
        monkeypatch.setenv("HW_RUN_JOBS", str(blocker / "jobs"))
        with pytest.raises(hw_run.HwRunError) as info:
            hw_run.run_task("sk-SECRETAGENT", "hi")
        assert "SECRET" not in str(info.value)

    def test_prompt_file_swapped_to_fifo_between_check_and_read_does_not_hang(
        self, env, tmp_path, monkeypatch
    ):
        path = tmp_path / "p.txt"
        path.write_text("ok")
        fifo = tmp_path / "swap.fifo"
        os.mkfifo(fifo)
        real_open = os.open
        swapped = []

        def swapping_open(p, flags, *a, **k):
            fd = real_open(p, flags, *a, **k)
            if Path(p) == path and not swapped:  # the swap happens right after the first open
                swapped.append(1)
                path.unlink()
                path.symlink_to(fifo)
            return fd

        monkeypatch.setattr(os, "open", swapping_open)
        box = {}
        worker = threading.Thread(
            target=lambda: box.update(r=hw_run.read_prompt_file(path)), daemon=True
        )
        worker.start()
        worker.join(timeout=3)
        if worker.is_alive():
            real_open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            pytest.fail("blocked after the swap")
        assert box["r"] == "ok"  # the descriptor opened first is the file that is read

    def test_invalid_effort_for_an_existing_agent_is_refused_not_echoed(
        self, env, tmp_path, monkeypatch, capsys
    ):
        blocker = tmp_path / "file"
        blocker.write_text("x")
        monkeypatch.setenv("HW_RUN_JOBS", str(blocker / "jobs"))
        rc = hw_run.main(["task", "--agent", "glm-pi", "--effort", "SYNTHETIC_INVALID_EFFORT", "hi"])
        out = capsys.readouterr().out
        assert rc == 2 and "refused" in out and "SYNTHETIC_INVALID_EFFORT" not in out
        monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path / "jobs"))
        rc = hw_run.main(["task", "--agent", "glm-pi", "--effort", "SYNTHETIC_INVALID_EFFORT", "hi"])
        assert rc == 2 and not (tmp_path / "jobs").exists()

    def test_listed_efforts_build_for_every_adapter(self, env):
        for agent, effort in (
            ("glm-pi", "max"), ("glm-5.3", "high"), ("agy", "low"), ("grok", "low"),
        ):
            hw_run.build_argv(agent, "hi", effort=effort)

    def test_a_level_the_model_does_not_list_is_refused_with_the_allowed_ones(self, env):
        for agent, effort in (("glm-pi", "medium"), ("grok", "xhigh"), ("glm-5.3", "max")):
            with pytest.raises(hw_run.HwRunError, match="not one of") as info:
                hw_run.build_argv(agent, "hi", effort=effort)
            assert "no automatic substitution" in str(info.value)

    def test_review_when_the_job_did_not_start_is_a_structured_refusal(
        self, env, tmp_path, monkeypatch, capsys
    ):
        import hw_accept

        blocker = tmp_path / "file"
        blocker.write_text("x")
        monkeypatch.setenv("HW_RUN_JOBS", str(blocker / "jobs"))
        diff = tmp_path / "d.diff"
        diff.write_text("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")
        rc = hw_accept.main(["review", "--agent", "glm-pi", "--diff", str(diff)])
        out = json.loads(capsys.readouterr().out)
        assert rc == 2 and out["status"] == "refused" and "launch_error" in out["reason"]





def test_explicit_implementation_mode_records_native_contract(env, tmp_path):
    fake(env, "pi", 'echo \'{"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}], "stopReason": "stop"}}\'')
    worktree = tmp_path / "owned-task-worktree"
    worktree.mkdir()
    result = hw_run.run_task("glm-pi", "implement only assigned scope", task_mode="implementation", workdir=worktree)
    request = read(Path(result["job_dir"]), "request.json")
    command = read(Path(result["job_dir"]), "command.json")
    assert request["task_mode"] == "implementation"
    assert request["write"] is True
    assert request["execution_contract"] == "full_access_bypass_flags"
    assert "HW_RUN_WRITE_MODE" not in command["env"]

@pytest.mark.parametrize("requested,observed,reason", [("medium", "high", "effort_mismatch"), ("low", None, "effort_unverified"), ("high", "high", None), ("low", "low", None)])
def test_effort_acceptance_survives_to_terminal_receipt(env, requested, observed, reason):
    message = {"role": "assistant", "model": "mdl", "content": [{"type": "text", "text": "synthetic done"}]}
    if observed is not None:
        message["thinkingLevel"] = observed
    import shlex
    fake(env, "pi", "printf '%s\\n' " + shlex.quote(json.dumps({"type": "message_end", "message": message})) + "\nprintf '%s\\n' '{\"type\":\"agent_end\"}'\n")
    result = hw_run.run_task("pi-levels", "synthetic", effort=requested, timeout_s=5)
    assert result["requested_effort"] == requested
    assert result["native_effort_token"] == requested
    assert result["observed_effort"] == observed
    assert result["effort_match"] == (None if observed is None else requested == observed)
    assert result["reason"] == reason
    assert result["status"] == ("ok" if reason is None else "failed")
    saved = read(Path(result["job_dir"]), "result.json")
    assert saved["reason"] == reason
    assert read(Path(result["job_dir"]), "status.json")["state"] == ("done" if reason is None else "failed")


def test_new_job_storage_is_private_under_permissive_umask(env):
    fake(env, "pi", _pi_says("synthetic"))
    old = os.umask(0o022)
    try:
        result = hw_run.run_task("glm-pi", "synthetic", timeout_s=5)
    finally:
        os.umask(old)
    job = Path(result["job_dir"])
    assert job.stat().st_mode & 0o777 == 0o700
    assert job.parent.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in job.iterdir() if p.is_file())


def test_sigterm_cli_stops_detached_provider_and_publishes_receipt(env, tmp_path):
    import signal
    fake(env, "pi", "echo '{\"type\":\"session\",\"id\":\"synthetic\"}'\nsleep 60\n")
    proc = subprocess.Popen([sys.executable, str(Path(hw_run.__file__)), "task", "--agent", "glm-pi", "--timeout", "2", "--task-mode", "implementation", "--workdir", str(tmp_path),
                             "synthetic\n\n## Готовые решения\nне применимо: синтетический тест"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    child = None
    try:
        deadline = time.monotonic() + 30  # загруженная машина стартует дольше 4 с
        status = None
        while time.monotonic() < deadline:
            paths = list((tmp_path / "jobs").glob("job-*/status.json"))
            if paths:
                status = paths[0]
                try:
                    child = json.loads(status.read_text()).get("pid")
                except ValueError:
                    pass
                if child: break
            time.sleep(0.03)
        assert child, "provider never started"
        proc.terminate()
        proc.communicate(timeout=5)
        assert not _dies_soon(child), "provider survived supervisor SIGTERM"
        receipt = read(status.parent, "result.json")
        assert receipt["status"] == "failed" and receipt["reason"] == "terminated"
        assert read(status.parent, "status.json")["state"] == "failed"
    finally:
        if proc.poll() is None: proc.kill(); proc.communicate()
        if child:
            try: os.killpg(child, signal.SIGKILL)
            except ProcessLookupError: pass


class TestTreeWatch:
    """Review 29.10: the watcher ran `git status` inside the agent's folder, and git executes
    code there (core.fsmonitor, .gitattributes clean filters); a workdir check taken once
    before supervision decided the whole job's file watch. The watcher now walks the job and
    working folder trees itself, bounded, over descriptors, starting nothing."""

    def test_fingerprint_moves_when_a_file_is_edited(self, tmp_path):
        root = tmp_path / "w"
        root.mkdir()
        (root / "f.txt").write_bytes(b"one\n")
        first = hw_run._tree_fingerprint(root)
        assert first is not None
        time.sleep(0.05)
        (root / "f.txt").write_bytes(b"two\n!")
        assert hw_run._tree_fingerprint(root) != first

    def test_same_size_rewrites_and_root_rename_are_visible(self, tmp_path):
        future = tmp_path / "future"
        future.write_bytes(b"x")
        os.utime(future, ns=(2_000_000_000_000_000_000, 2_000_000_000_000_000_000))
        other = tmp_path / "other"
        other.write_bytes(b"a")
        before = hw_run._tree_fingerprint(tmp_path)
        for content in (b"b", b"c", b"d"):
            time.sleep(0.01)  # allow filesystems with coarse timestamp resolution to advance
            other.write_bytes(content)
            after = hw_run._tree_fingerprint(tmp_path)
            assert after != before
            before = after
        other.rename(tmp_path / "renamed")
        assert hw_run._tree_fingerprint(tmp_path) != before

    def test_symlinked_folder_is_counted_but_never_entered(self, tmp_path):
        """A link swapped in for a folder counts as one entry; whatever happens behind it
        (more files, bigger files, newer mtimes) stays out of the fingerprint."""
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "a.bin").write_bytes(b"x" * 100)
        job = tmp_path / "job"
        job.mkdir()
        (job / "link").symlink_to(outside)
        before = hw_run._tree_fingerprint(job)
        assert before is not None
        (outside / "a.bin").write_bytes(b"y" * 200)
        (outside / "b.bin").write_bytes(b"z" * 300)
        assert hw_run._tree_fingerprint(job) == before

    def test_two_thousand_nested_folders_do_not_crash_the_walk(self, tmp_path, monkeypatch):
        # Paths past PATH_MAX can only be built relatively; the walk itself uses descriptors.
        root = tmp_path / "deep"
        root.mkdir()
        monkeypatch.chdir(root)
        for _ in range(2000):
            os.mkdir("d")
            os.chdir("d")
        result = hw_run._tree_fingerprint(root)
        assert isinstance(result, bytes)  # bounded and truncated, no RecursionError

    def test_entry_limit_produces_known_truncated_sample(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "TREE_MAX_ENTRIES", 50)
        root = tmp_path / "many"
        root.mkdir()
        for i in range(60):
            (root / f"f{i}").write_bytes(b"x")
        assert hw_run._tree_fingerprint(root) is not None

    def test_truncated_tree_is_not_a_progress_signal(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "TREE_MAX_ENTRIES", 50)
        root = tmp_path / "many"
        root.mkdir()
        for i in range(60):
            (root / f"f{i}").write_bytes(b"x")
        before = hw_run._tree_fingerprint(root)
        (root / "f0").write_bytes(b"changed")
        assert before == hw_run._tree_fingerprint(root) == b""
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.02)
        monkeypatch.setattr(hw_run, "POLL_S", 0.01)
        monkeypatch.setattr(hw_run, "_kill_group", lambda proc, expect_start=None: None)
        class Proc:
            def poll(self):
                return None
        count = iter(range(1000))
        monkeypatch.setattr(hw_run, "_size", lambda path: next(count))
        monkeypatch.setattr(hw_run, "_progress_probe", lambda job, workdir, stop: (b"job", hw_run._tree_fingerprint(root)))
        assert hw_run._supervise(Proc(), tmp_path, 0.5, 30, stall_timeout_s=0.2, early_output=False)[0] == "timeout"
        monkeypatch.setattr(hw_run, "_size", lambda path: 0)
        assert hw_run._supervise(Proc(), tmp_path, 0.8, 30, stall_timeout_s=0.2, early_output=False)[0] == "stalled"

    def test_workdir_symlink_and_unreadable_subdirectory(self, tmp_path, monkeypatch):
        root = tmp_path / "root"
        root.mkdir()
        (root / "blocked").mkdir()
        link = tmp_path / "link"
        link.symlink_to(root, target_is_directory=True)
        real_open = os.open

        def denied(path, flags, *args, **kwargs):
            if path == "blocked":
                raise PermissionError("denied")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(hw_run.os, "open", denied)
        assert hw_run._tree_fingerprint(link) is not None

    def test_unreadable_directory_still_stalls_silent_agent(self, env, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.1)
        work = tmp_path / "work"
        work.mkdir()
        real_open = os.open
        def denied(path, flags, *args, **kwargs):
            if path == "blocked":
                raise PermissionError("denied")
            return real_open(path, flags, *args, **kwargs)
        monkeypatch.setattr(hw_run.os, "open", denied)
        fake(env, "pi", 'echo \'{"type":"session","id":"s1"}\'\nmkdir blocked\nsleep 30\n')
        result = hw_run.run_task("glm-pi", "hi", start_timeout_s=2, stall_timeout_s=1, workdir=work, write=True)
        assert result["reason"] == "stalled"

    def test_many_sibling_directories_fit_low_descriptor_limit(self, tmp_path):
        root = tmp_path / "many"
        root.mkdir()
        for i in range(2000):
            (root / str(i)).mkdir()
        script = (
            "import resource, sys; resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64)); "
            "sys.path.insert(0, sys.argv[1]); import hw_run; "
            "assert hw_run._tree_fingerprint(__import__('pathlib').Path(sys.argv[2])) is not None"
        )
        subprocess.run([sys.executable, "-c", script, str(Path(hw_run.__file__).parent), str(root)], check=True)

    def test_watcher_starts_no_program_inside_the_agent_folder(self, env, tmp_path, monkeypatch):
        """A hostile .git fires core.fsmonitor (and .gitattributes could fire clean filters)
        on `git status`; the watcher runs no git there at all, so nothing inside the agent's
        folder can execute during a sample."""
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.2)
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
        fsmonitor_fired = repo / "fsmonitor.fired"
        config = repo / ".git" / "config"
        config.write_text(
            config.read_text(encoding="utf-8")
            + f"\n[core]\n\tfsmonitor = touch {fsmonitor_fired}\n"
            + '[filter "trap"]\n\tclean = touch trap-filter.fired\n\tsmudge = cat\n',
            encoding="utf-8",
        )
        (repo / ".gitattributes").write_text("* filter=trap\n", encoding="utf-8")
        # The trap really fires on a plain status of this very folder: one run, then reset.
        subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"], check=False, capture_output=True
        )
        assert fsmonitor_fired.exists(), "the trap itself does not fire: the test proves nothing"
        fsmonitor_fired.unlink()
        fake(env, "pi", 'echo \'{"type":"session","id":"s1"}\'\nsleep 30\n')
        result = hw_run.run_task(
            "glm-pi", "hi", start_timeout_s=2, stall_timeout_s=1, workdir=repo, write=True
        )
        assert result["reason"] == "stalled"  # the watch itself still works over that repo
        assert not fsmonitor_fired.exists()

    def test_quiet_worker_in_a_repo_subdirectory_is_not_stalled(self, env, tmp_path, monkeypatch):
        """The old fingerprint compared `git status` text, which does not change when an
        already-modified file is edited again — and its paths were repo-root-relative, so a
        workdir below the top saw nothing at all. The mtime walk sees every edit."""
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.2)
        repo = tmp_path / "repo"
        (repo / "sub").mkdir(parents=True)

        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

        git("init", "-q")
        git("config", "user.email", "test@example.test")
        git("config", "user.name", "test")
        (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        git("add", "seed.txt")
        git("commit", "-qm", "seed")
        fake(
            env,
            "pi",
            """
            echo '{"type":"session","id":"s1"}'
            for i in $(seq 14); do sleep 0.3; echo "$i" >> work.txt; done
        """
            + _pi_says("done"),
        )
        result = hw_run.run_task(
            "glm-pi", "hi", start_timeout_s=2, stall_timeout_s=1, workdir=repo / "sub", write=True
        )
        assert result["reason"] != "stalled"

    def test_stall_fires_in_a_git_repo_without_a_first_commit(self, env, tmp_path, monkeypatch):
        """`git init` only, no HEAD yet: the old watcher needed `rev-parse HEAD` for every
        sample and never stalled such a job; the tree watch needs no git at all."""
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.2)
        repo = tmp_path / "fresh"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
        fake(env, "pi", 'echo \'{"type":"session","id":"s1"}\'\nsleep 30\n')
        result = hw_run.run_task(
            "glm-pi", "hi", start_timeout_s=2, stall_timeout_s=1, workdir=repo, write=True
        )
        assert result["reason"] == "stalled" and result["idle_s"] >= 1

    def test_one_failed_sample_does_not_switch_the_tree_watch_off(
        self, env, tmp_path, monkeypatch
    ):
        """The first sample failing must not decide the whole job: the old code asked git once
        before supervision started, and one failure there silenced file watching for good."""
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.2)
        real = hw_run._tree_fingerprint
        calls = {"n": 0}

        def first_unknown(root, stop):
            calls["n"] += 1
            return None if calls["n"] == 1 else real(root, stop)

        monkeypatch.setattr(hw_run, "_tree_fingerprint", first_unknown)
        work = tmp_path / "w"
        work.mkdir()
        fake(
            env,
            "pi",
            """
            echo '{"type":"session","id":"s1"}'
            for i in $(seq 10); do sleep 0.25; echo x >> w.txt; done
        """
            + _pi_says("done"),
        )
        result = hw_run.run_task(
            "glm-pi", "hi", start_timeout_s=2, stall_timeout_s=1, workdir=work, write=True
        )
        assert result["reason"] != "stalled"

    def test_disabled_watch_does_not_sample(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "_tree_fingerprint", lambda root: pytest.fail("unexpected sample"))
        class Proc:
            pid = 2**30
            def poll(self):
                return 0
        assert hw_run._supervise(Proc(), tmp_path, None, 30, stall_timeout_s=0) == (None, None)

    def test_supervisor_never_signals_reused_group(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "_cancelled", lambda job: True)
        monkeypatch.setattr(hw_run, "group_alive", lambda pgid: True)
        monkeypatch.setattr(hw_run.os, "getpgid", lambda pid: pid)
        monkeypatch.setattr(hw_run, "start_ticks", lambda pid: 222)
        signals = []
        monkeypatch.setattr(hw_run.os, "killpg", lambda *args: signals.append(args))
        class Proc:
            pid = 123456
            def poll(self):
                return None
            def wait(self, timeout):
                pass
        assert hw_run._supervise(Proc(), tmp_path, None, 30, expect_start=111)[0] == "cancelled"
        assert not signals

    def test_reaped_leader_group_disappears_after_term(self, tmp_path, monkeypatch):
        signals = []
        def killpg(pgid, sig):
            if sig == 0:
                if signals:
                    raise ProcessLookupError
            else:
                signals.append((pgid, sig))
        monkeypatch.setattr(hw_run.os, "killpg", killpg)
        monkeypatch.setattr(hw_run.os, "getpgid", lambda pid: 123456 if pid == 123457 else (_ for _ in ()).throw(ProcessLookupError()))
        monkeypatch.setattr(hw_run.os, "listdir", lambda path: ["123457"])
        fields = [b"S", b"1", b"123456"] + [b"0"] * 16 + [b"111"]
        monkeypatch.setattr(hw_run.Path, "read_bytes", lambda self: b"123457 (child) " + b" ".join(fields))
        monkeypatch.setattr(hw_run, "KILL_GRACE_S", 0)
        class Proc:
            pid = 123456
            def poll(self):
                return 0
        assert hw_run._supervise(Proc(), tmp_path, None, 30, stall_timeout_s=0, expect_start=111) == (None, None)
        assert signals == [(123456, hw_run.signal.SIGTERM)]

    def test_group_requires_recorded_start(self, monkeypatch):
        monkeypatch.setattr(hw_run, "group_alive", lambda pgid: True)
        monkeypatch.setattr(hw_run.os, "getpgid", lambda pid: pid)
        monkeypatch.setattr(hw_run, "start_ticks", lambda pid: 111)
        signals = []
        monkeypatch.setattr(hw_run.os, "killpg", lambda *args: signals.append(args))
        assert not hw_run.kill_group(123456)
        assert not signals

    def test_group_signals_matching_leader(self, monkeypatch):
        monkeypatch.setattr(hw_run, "group_alive", lambda pgid: True)
        monkeypatch.setattr(hw_run.os, "getpgid", lambda pid: pid)
        monkeypatch.setattr(hw_run, "start_ticks", lambda pid: 111)
        monkeypatch.setattr(hw_run, "KILL_GRACE_S", 0)
        signals = []
        monkeypatch.setattr(hw_run.os, "killpg", lambda *args: signals.append(args))
        hw_run.kill_group(123456, 111)
        assert signals == [(123456, hw_run.signal.SIGTERM), (123456, hw_run.signal.SIGKILL)]

    def test_proc_does_not_prove_orphan_group(self, monkeypatch):
        monkeypatch.setattr(hw_run, "group_alive", lambda pgid: True)
        monkeypatch.setattr(hw_run.os, "getpgid", lambda pid: 123456 if pid == 123457 else (_ for _ in ()).throw(ProcessLookupError()))
        monkeypatch.setattr(hw_run.os, "listdir", lambda path: ["123457"])
        fields = ["S", "1", "123456"] + ["0"] * 16 + ["100"]
        monkeypatch.setattr(hw_run.Path, "read_bytes", lambda self: ("123457 (child) " + " ".join(fields)).encode())
        signals = []
        monkeypatch.setattr(hw_run.os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))
        class Proc:
            pid = 123456
            def poll(self):
                return 0
        assert not hw_run.kill_group(123456, 111, Proc())
        assert not signals

    def test_start_ticks_handles_non_utf8_comm(self, monkeypatch):
        fields = [b"S", b"1", b"123456"] + [b"0"] * 16 + [b"111"]
        monkeypatch.setattr(hw_run.Path, "read_bytes", lambda self: b"123456 (\xff) () " + b" ".join(fields))
        assert hw_run.start_ticks(123456) == 111

    def test_supervisor_cleanup_handles_non_utf8_comm(self, tmp_path, monkeypatch):
        fields = [b"S", b"1", b"123456"] + [b"0"] * 16 + [b"111"]
        monkeypatch.setattr(hw_run.Path, "read_bytes", lambda self: b"123456 (\xff) () " + b" ".join(fields))
        monkeypatch.setattr(hw_run, "_cancelled", lambda job: True)
        monkeypatch.setattr(hw_run, "group_alive", lambda pgid: True)
        monkeypatch.setattr(hw_run.os, "getpgid", lambda pid: pid)
        signals = []
        monkeypatch.setattr(hw_run.os, "killpg", lambda *args: signals.append(args))
        monkeypatch.setattr(hw_run, "KILL_GRACE_S", 0)
        class Proc:
            pid = 123456
            def poll(self):
                return None
            def wait(self, timeout):
                pass
        assert hw_run._supervise(Proc(), tmp_path, None, 30, expect_start=111)[0] == "cancelled"
        assert signals == [(123456, hw_run.signal.SIGTERM), (123456, hw_run.signal.SIGKILL)]

    def test_orphan_group_refuses_reused_leader(self, monkeypatch):
        monkeypatch.setattr(hw_run, "group_alive", lambda pgid: True)
        monkeypatch.setattr(hw_run.os, "getpgid", lambda pid: pid)
        monkeypatch.setattr(hw_run, "start_ticks", lambda pid: 222)
        signals = []
        monkeypatch.setattr(hw_run.os, "killpg", lambda *args: signals.append(args))
        hw_run.kill_group(123456, 111)
        assert not signals

    def test_orphan_group_refuses_older_member(self, monkeypatch):
        monkeypatch.setattr(hw_run, "group_alive", lambda pgid: True)
        monkeypatch.setattr(hw_run.os, "getpgid", lambda pid: 123456 if pid == 123457 else (_ for _ in ()).throw(ProcessLookupError()))
        monkeypatch.setattr(hw_run.os, "listdir", lambda path: ["123457"])
        fields = ["S", "1", "123456"] + ["0"] * 16 + ["100"]
        monkeypatch.setattr(hw_run.Path, "read_bytes", lambda self: ("123457 (child) " + " ".join(fields)).encode())
        signals = []
        monkeypatch.setattr(hw_run.os, "killpg", lambda *args: signals.append(args))
        hw_run.kill_group(123456, 111)
        assert not signals

    def test_orphan_group_rechecks_members_before_kill(self, monkeypatch):
        monkeypatch.setattr(hw_run, "group_alive", lambda pgid: True)
        monkeypatch.setattr(hw_run.os, "getpgid", lambda pid: 123456 if pid == 123457 else (_ for _ in ()).throw(ProcessLookupError()))
        monkeypatch.setattr(hw_run.os, "listdir", lambda path: ["123457"])
        signals = []
        def stat(self):
            started = 111 if not signals else 100
            return ("123457 (child) " + " ".join(["S", "1", "123456"] + ["0"] * 16 + [str(started)])).encode()
        monkeypatch.setattr(hw_run.Path, "read_bytes", stat)
        monkeypatch.setattr(hw_run.os, "killpg", lambda *args: signals.append(args))
        monkeypatch.setattr(hw_run, "KILL_GRACE_S", 0)
        class Proc:
            pid = 123456
            def poll(self):
                return 0
        assert not hw_run.kill_group(123456, 111, Proc())
        assert signals == [(123456, hw_run.signal.SIGTERM)]

    def test_unverified_orphan_is_recorded_in_status(self, tmp_path, monkeypatch):
        job = tmp_path / "job"
        job.mkdir()
        hw_run.write_json(job / "status.json", {"state": "running", "pid": 123456})
        monkeypatch.setattr(hw_run, "pid_alive", lambda pid: False)
        monkeypatch.setattr(hw_run, "group_alive", lambda pgid: True)
        monkeypatch.setattr(hw_run.os, "getpgid", lambda pid: (_ for _ in ()).throw(ProcessLookupError()))
        signals = []
        monkeypatch.setattr(hw_run.os, "killpg", lambda *args: signals.append(args))
        assert hw_run.job_status(job)["survivors_unverified"] is True
        assert not signals
        assert hw_run.read_json(job / "status.json")["survivors_unverified"] is True

    def test_group_reused_after_term_is_not_killed(self, monkeypatch):
        monkeypatch.setattr(hw_run, "group_alive", lambda pgid: True)
        monkeypatch.setattr(hw_run.os, "getpgid", lambda pid: pid)
        signals = []
        monkeypatch.setattr(hw_run, "start_ticks", lambda pid: 111 if not signals else 222)
        monkeypatch.setattr(hw_run.os, "killpg", lambda *args: signals.append(args))
        monkeypatch.setattr(hw_run, "KILL_GRACE_S", 0)
        hw_run.kill_group(123456, 111)
        assert signals == [(123456, hw_run.signal.SIGTERM)]

    def test_scandir_collection_stops_at_entry_limit(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "TREE_MAX_ENTRIES", 1000)
        count = [0]
        class Scan:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def __iter__(self):
                for i in range(300_000):
                    count[0] += 1
                    yield type("Entry", (), {"name": str(i)})()
        monkeypatch.setattr(hw_run.os, "scandir", lambda fd: Scan())
        assert hw_run._tree_fingerprint(tmp_path) == b""
        assert count[0] <= 1001

    def test_replaced_workdir_does_not_supply_progress(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "POLL_S", 0.01)
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.02)
        monkeypatch.setattr(hw_run, "_kill_group", lambda proc, expect_start=None: None)
        job = tmp_path / "job"
        job.mkdir()
        (job / "stdout.txt").touch()
        (job / "stderr.txt").touch()
        work = tmp_path / "work"
        work.mkdir()
        busy = tmp_path / "busy"
        busy.mkdir()
        real = hw_run._progress_probe
        calls = []
        def sample(job, root, stop):
            result = real(job, root, stop)
            calls.append(1)
            if len(calls) == 1:
                work.rename(tmp_path / "saved")
                work.symlink_to(busy, target_is_directory=True)
            (busy / "changing").write_text(str(len(calls)))
            return result
        monkeypatch.setattr(hw_run, "_progress_probe", sample)
        class Proc:
            def poll(self):
                return None
        assert hw_run._supervise(Proc(), job, 1, 30, stall_timeout_s=0.2, workdir=work, early_output=False)[0] == "stalled"

    def test_cancel_stops_each_measurement_thread(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "POLL_S", 0.01)
        monkeypatch.setattr(hw_run, "_kill_group", lambda proc, expect_start=None: None)
        active = []
        seen = []
        def probe(job, workdir, stop):
            seen.append(stop)
            active.append(stop)
            stop.wait(2)
            active.remove(stop)
            return None, None
        monkeypatch.setattr(hw_run, "_progress_probe", probe)
        class Proc:
            def poll(self):
                return None
        for _ in range(5):
            start = time.monotonic()
            monkeypatch.setattr(hw_run, "_cancelled", lambda job: time.monotonic() - start > 0.05)
            assert hw_run._supervise(Proc(), tmp_path, None, 30, stall_timeout_s=1, early_output=False)[0] == "cancelled"
            assert not active
        assert len(seen) == 5 and not active

    @pytest.mark.parametrize("failure", ["dup", "start"])
    def test_probe_start_failure_closes_duplicate_roots(self, tmp_path, monkeypatch, failure):
        real_dup, real_close = hw_run.os.dup, hw_run.os.close
        duplicated, closed = [], []
        def dup(fd):
            if failure == "dup" and duplicated:
                raise OSError(24, "too many open files")
            result = real_dup(fd)
            duplicated.append(result)
            return result
        def close(fd):
            closed.append(fd)
            real_close(fd)
        monkeypatch.setattr(hw_run.os, "dup", dup)
        monkeypatch.setattr(hw_run.os, "close", close)
        # the cancel check reads status.json through its own fds; only the probe's are counted
        monkeypatch.setattr(hw_run, "_cancelled", lambda job: False)
        if failure == "start":
            monkeypatch.setattr(hw_run.threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("start")))
        class Proc:
            def poll(self):
                return None
        with pytest.raises((OSError, RuntimeError)):
            hw_run._supervise(Proc(), tmp_path, None, 30, workdir=tmp_path, early_output=False)
        assert len(duplicated) == (1 if failure == "dup" else 2)
        assert all(fd in closed for fd in duplicated)
        assert len(closed) == (3 if failure == "dup" else 4)

    def test_stuck_probe_does_not_accumulate_after_cancellations(self, tmp_path, monkeypatch):
        release = hw_run.threading.Event()
        entered = hw_run.threading.Event()
        active = []
        def probe(job, roots, stop):
            active.append(1)
            entered.set()
            release.wait(10)
            active.pop()
            return (None, None)
        monkeypatch.setattr(hw_run, "_progress_probe", probe)
        monkeypatch.setattr(hw_run, "POLL_S", 0.005)
        monkeypatch.setattr(hw_run, "_kill_group", lambda *args: None)
        class Proc:
            def poll(self):
                return None
        try:
            for _ in range(3):
                start = time.monotonic()
                monkeypatch.setattr(hw_run, "_cancelled", lambda job: time.monotonic() - start > 0.05)
                assert hw_run._supervise(Proc(), tmp_path, None, 30, stall_timeout_s=1, early_output=False)[0] == "cancelled"
                assert entered.is_set() and len(active) <= 1
        finally:
            release.set()
            deadline = time.monotonic() + 2
            while active and time.monotonic() < deadline:
                time.sleep(0.01)
        assert not active

    def test_slow_sample_does_not_block_cancellation(self, tmp_path):
        # Отмена supervise обязана завершиться, пока медленный образец ещё
        # держит барьер: медленный образец не может держать отмену. Проверяется
        # порядок событий, а не порог на настоящих часах. Сценарий идёт в
        # ДОЧЕРНЕМ процессе: образец ждёт барьер без таймаута, поэтому
        # реализация, у которой отмена ждёт образец, зависает, и единственное
        # ограничение по времени - внешний watchdog родителя (30 с, затем kill).
        # Зависший опрос не остаётся живым потоком в pytest и не переживает
        # откат monkeypatch.
        child_code = textwrap.dedent("""
            import json, os, sys, threading
            from pathlib import Path
            sys.path.insert(0, sys.argv[1])
            import hw_run
            workdir = Path(sys.argv[2])
            hw_run.POLL_S = 0.01
            release = threading.Event()
            probe_entered = threading.Event()
            cancel_requested = threading.Event()
            def slow_fingerprint(root, stop=None):
                probe_entered.set()
                release.wait()  # без таймаута: сам образец не заканчивается
                return b"sample"
            hw_run._tree_fingerprint = slow_fingerprint
            hw_run._kill_group = lambda proc, expect_start=None: None
            hw_run._cancelled = lambda job: cancel_requested.is_set()
            class Proc:
                def poll(self):
                    return None
            def cancel_later():
                probe_entered.wait()  # отмена приходит, когда образец уже держит барьер
                cancel_requested.set()
            threading.Thread(target=cancel_later, daemon=True).start()
            result = hw_run._supervise(Proc(), workdir, None, 30, stall_timeout_s=5, early_output=False)
            print(json.dumps({"state": result[0], "barrier_released": release.is_set()}), flush=True)
            os._exit(0)
        """)
        module_dir = str(Path(hw_run.__file__).resolve().parent)
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", child_code, module_dir, str(tmp_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            try:
                out, err = child.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                pytest.fail("зависло: отмена ждёт медленный образец (нет ответа за 30 с)")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
        assert child.returncode == 0, err
        report = json.loads(out.strip().splitlines()[-1])
        assert report["state"] == "cancelled", report
        assert not report["barrier_released"], (
            "отмена дождалась отпускания барьера - медленный образец заблокировал отмену")

    def test_silent_agent_editing_files_is_started(self, env, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.1)
        work = tmp_path / "work"
        work.mkdir()
        fake(env, "pi", 'sleep 0.3\necho x > progress.txt\nsleep 3\n' + _pi_says("done"))
        result = hw_run.run_task("glm-pi", "hi", start_timeout_s=1, stall_timeout_s=5, workdir=work, write=True)
        assert result["reason"] != "no_start"

    @pytest.mark.parametrize("emit_output", [True, False])
    def test_output_growth_during_slow_probe_prevents_stall(self, tmp_path, monkeypatch, emit_output):
        # A single progress event during a >stall-threshold probe must refresh the
        # deadline. Finish AFTER that result is consumed but BEFORE fresh output
        # itself becomes stale. No real scheduler or provider participates.
        class Clock:
            now = 0.0
            def monotonic(self):
                return self.now
            def sleep(self, seconds):
                self.now = round(self.now + seconds, 6)
        clock = Clock()
        probes = []
        class ScheduledProbe:
            def __init__(self, target, args, daemon):
                self.target, self.args = target, args
            def start(self):
                probes.append(clock.now)
                self.ready = clock.now + (0.23 if len(probes) == 2 else 0)
                self.target(*self.args)
            def is_alive(self):
                return clock.now < self.ready
            def join(self, timeout):
                pass
        monkeypatch.setattr(hw_run, "time", clock)
        monkeypatch.setattr(hw_run.threading, "Thread", ScheduledProbe)
        monkeypatch.setattr(hw_run, "_PROBE_THREAD", None)
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.02)
        monkeypatch.setattr(hw_run, "POLL_S", 0.005)
        monkeypatch.setattr(hw_run, "_kill_group", lambda *args: None)
        monkeypatch.setattr(hw_run, "kill_group", lambda *args: None)
        monkeypatch.setattr(hw_run, "_progress_probe", lambda *args: (b"same", False))
        output = tmp_path / "stdout.txt"
        output.touch()
        (tmp_path / "stderr.txt").touch()
        writes = []
        class Proc:
            pid = 123456
            def poll(self):
                if emit_output and clock.now > 0.15 and not writes:
                    output.write_text("fresh output")
                    writes.append(clock.now)
                return 0 if clock.now > 0.26 else None
        reason = hw_run._supervise(Proc(), tmp_path, 1, 30, stall_timeout_s=0.12, early_output=False)[0]
        assert probes[:2] == [0, 0.02]
        assert reason == (None if emit_output else "stalled")
        assert writes == ([0.155] if emit_output else [])
        assert clock.now == (0.265 if emit_output else 0.25)

    def test_growing_output_counts_when_tree_unknown(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.02)
        monkeypatch.setattr(hw_run, "POLL_S", 0.01)
        count = iter(range(1000))
        monkeypatch.setattr(hw_run, "_size", lambda path: next(count))
        monkeypatch.setattr(hw_run, "_progress_probe", lambda job, workdir, stop: (b"job", None))
        monkeypatch.setattr(hw_run, "_kill_group", lambda proc, expect_start=None: None)
        class Proc:
            def poll(self):
                return None
        assert hw_run._supervise(Proc(), tmp_path, 0.65, 30, stall_timeout_s=0.2, early_output=False)[0] == "timeout"

    def test_start_watch_samples_tree_when_stall_disabled(self, tmp_path, monkeypatch):
        (tmp_path / "stdout.txt").touch()
        (tmp_path / "stderr.txt").touch()
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.02)
        monkeypatch.setattr(hw_run, "POLL_S", 0.01)
        monkeypatch.setattr(hw_run, "_kill_group", lambda proc, expect_start=None: None)
        monkeypatch.setattr(hw_run, "kill_group", lambda pid, expect_start=None, proc=None: None)
        work = tmp_path / "work"
        work.mkdir()
        start = time.monotonic()
        class Proc:
            pid = 1
            def poll(self):
                elapsed = time.monotonic() - start
                (work / "progress").write_text(str(elapsed))
                return 0 if elapsed > 2.0 else None
        # Окно старта 1 с, выход через 2 с: без замеров дерева был бы no_start. Прежние 0.15 с не
        # выдерживали квоту CPU раннера CI (#650: прогон 47645160471, воспроизведено под CPUQuota=5%).
        assert hw_run._supervise(Proc(), tmp_path, None, 1.0, stall_timeout_s=0, workdir=work)[0] is None

    def test_permanent_unknown_eventually_stalls(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.05)
        monkeypatch.setattr(hw_run, "POLL_S", 0.01)
        monkeypatch.setattr(hw_run, "_tree_fingerprint", lambda root, stop: None)
        monkeypatch.setattr(hw_run, "_kill_group", lambda proc, expect_start=None: None)
        class Proc:
            def poll(self):
                return None
        start = time.monotonic()
        assert hw_run._supervise(Proc(), tmp_path, 2, 30, stall_timeout_s=0.3, early_output=False)[0] == "stalled"
        assert 0.55 <= time.monotonic() - start < 1.2

    def test_known_changes_survive_unknown_samples(self, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.04)
        monkeypatch.setattr(hw_run, "POLL_S", 0.005)
        monkeypatch.setattr(hw_run, "_kill_group", lambda *args: None)
        monkeypatch.setattr(hw_run, "kill_group", lambda *args: None)
        values = iter([b"A", None, b"B", None, b"C", None, b"D", None, b"E"])
        count = [0]
        def probe(job, roots, stop):
            count[0] += 1
            return (next(values), False)
        monkeypatch.setattr(hw_run, "_progress_probe", probe)
        class Proc:
            pid = 123456
            def poll(self):
                return 0 if count[0] >= 9 else None
        assert hw_run._supervise(Proc(), tmp_path, 1, 30, stall_timeout_s=0.1, early_output=False)[0] is None

    def test_unknown_samples_do_not_count_as_idle(self, tmp_path, monkeypatch):
        """Known → several unknowns → known unchanged: the unknown span is not idle, only
        known time without progress counts toward the stall threshold (P2 review 29.10).

        The clock moves only per sample (STEP each), so scheduler delays under CI load
        cannot stretch the known span (flaky in canon 09.12). At the 8th sample 0.4 s
        have passed: more than the 0.3 s threshold, so without the unknown-span
        exclusion this would be "stalled"."""
        STEP = 0.05
        monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0)  # next sample as soon as one finishes
        monkeypatch.setattr(hw_run, "POLL_S", 0.01)
        state = {"n": 0}
        KNOWN = (10, 5, 12345)

        def sample(root, stop):
            state["n"] += 1
            return KNOWN if state["n"] <= 1 or state["n"] > 5 else None

        class SampleClock:
            def __getattr__(self, name):
                return getattr(time, name)

            def monotonic(self):
                return state["n"] * STEP

        monkeypatch.setattr(hw_run, "time", SampleClock())
        monkeypatch.setattr(hw_run, "_tree_fingerprint", sample)
        killed = []
        monkeypatch.setattr(hw_run, "_kill_group", lambda proc, expect_start=None: killed.append(proc))
        job = tmp_path / "job"
        job.mkdir()

        class Proc:
            pid = 2**30  # a group id nothing else owns; kill_group would refuse it anyway

            def poll(self):
                # Real-time guard: a sampling regression must fail, not hang with the clock at 0.
                assert time.monotonic() < real_deadline, "no samples: supervision loop stuck"
                return None if state["n"] < 8 else 0  # the agent "exits" after the 8th sample

        real_deadline = time.monotonic() + 10
        verdict, idle = hw_run._supervise(
            Proc(), job, None, 30, stall_timeout_s=0.3, workdir=None, early_output=False
        )
        assert (verdict, idle) == (None, None) and not killed


def test_unwrapped_launch_env_is_a_whitelist(monkeypatch, tmp_path):
    # владелец 19.11.2026: правщик не получает токены сессии из окружения координатора
    for name in ("ORCA_AGENT_HOOK_TOKEN", "CLAUDE_CODE_MESSAGING_TOKEN", "VPN_SSH_KEY",
                 "GIT_ASKPASS", "GIT_CONFIG_COUNT", "SSH_AUTH_SOCK", "SOME_API_KEY"):
        monkeypatch.setenv(name, "secret-value")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1")
    env = hw_run.launch_env([], {"ADAPTER_ONLY": "1"}, tmp_path)
    assert "secret-value" not in env.values()
    assert env["PATH"] == "/usr/bin" and env["HOME"] == str(tmp_path)
    assert env["XDG_RUNTIME_DIR"] == "/run/user/1"
    assert env["ADAPTER_ONLY"] == "1" and env["PWD"] == str(tmp_path)
    assert set(env) <= set(hw_run.WORKER_ENV_ALLOW) | {"ADAPTER_ONLY", "PWD"}


def test_wrapped_launch_env_stays_empty():
    assert hw_run.launch_env(["bwrap"], {"X": "1"}, None) == {}


def test_git_read_of_work_folder_gets_whitelisted_env(monkeypatch, tmp_path):
    # фильтр или хук, оставленный агентом в рабочей папке, запускается внутри git
    monkeypatch.setenv("ORCA_AGENT_HOOK_TOKEN", "secret-value")
    seen = {}

    def fake_run(argv, **kw):
        seen["env"] = kw.get("env")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(hw_run.subprocess, "run", fake_run)
    hw_run._git_read(tmp_path, "status", "--porcelain")
    assert seen["env"] is not None and "ORCA_AGENT_HOOK_TOKEN" not in seen["env"]
