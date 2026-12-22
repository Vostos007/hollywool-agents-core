"""Tests for unified read-only `hw-run advise` across Claude, AGY, and Codex Shells."""

import json
import os
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402
import limits as live_limits  # noqa: E402
from test_family_names import ROOT, source  # noqa: E402, F401
from test_hw_run import env, fake, plain_env, read  # noqa: E402, F401


@pytest.fixture
def advise_env(env, source, monkeypatch):
    import hw_limits

    monkeypatch.setattr(hw_limits, "active", lambda: {})
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    monkeypatch.delenv("HW_RUN_SHELL", raising=False)
    for var, _shell in hw_run.hw_run_view().SHELL_SESSION_VARS:
        monkeypatch.delenv(var, raising=False)
    return env


def test_advisor_automatic_skips_auth_but_explicit_allowed(advise_env, monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(hw_run.time, "time", lambda: now)
    monkeypatch.setattr(hw_scores, "read_records", lambda: [
        {"kind": "run", "agent": "astra-codex", "status": "failed", "reason": "auth", "ts": now - 60}])
    assert hw_run.pick_advisor("agy")["advisor"] == "astra-pi"
    assert hw_run.pick_advisor("agy", agent="astra-codex")["advisor"] == "astra-codex"


def test_claude_shell_uses_builtin_fable_without_subprocess_and_falls_back_to_astra(advise_env, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("builtin claude advise spawned process"))
    assert hw_run.main(["advise", "--shell", "claude", "check design"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok" and out["shell"] == "claude"
    assert out["advisor"] == "fable" and out["builtin"] is True and out["cross_family"] is True

    # With --fallback, claude routes strictly cross-family to astra-codex in read-only review mode
    work = tmp_path / "repo"
    work.mkdir()
    assert hw_run.main(["advise", "--shell", "claude", "--fallback", "--plan-only",
                        "--workdir", str(work), "check design"]) == 0
    fb = json.loads(capsys.readouterr().out)
    assert fb["shell"] == "claude" and fb["advisor"] == "astra-codex" and fb["builtin"] is False
    assert fb["journal"]["task_mode"] == "review" and fb["journal"]["work_kind"] == "council"


def test_agy_and_codex_shells_route_cross_family_with_quota_fallbacks(advise_env, monkeypatch, capsys, tmp_path):
    work = tmp_path / "repo"
    work.mkdir()

    # AGY -> astra-codex -> astra-pi
    assert hw_run.main(["advise", "--shell", "agy", "--plan-only", "--workdir", str(work), "question"]) == 0
    agy_plan = json.loads(capsys.readouterr().out)
    assert agy_plan["advisor"] == "astra-codex" and agy_plan["cross_family"] is True
    assert agy_plan["journal"]["task_mode"] == "review" and agy_plan["journal"]["work_kind"] == "council"

    monkeypatch.setattr(live_limits, "assess", lambda provider, data=None: {"limited": provider == "codex"})
    monkeypatch.setattr(live_limits, "reason", lambda provider, data=None: "codex full")
    assert hw_run.main(["advise", "--shell", "agy", "--plan-only", "--workdir", str(work), "question"]) == 0
    assert json.loads(capsys.readouterr().out)["advisor"] == "astra-pi"

    # Codex -> opus-claude -> opus-agy -> gemini-4-neon
    monkeypatch.setattr(live_limits, "assess", lambda provider, data=None: {"limited": False})
    assert hw_run.main(["advise", "--shell", "codex", "--plan-only", "--workdir", str(work), "question"]) == 0
    assert json.loads(capsys.readouterr().out)["advisor"] == "opus-claude"

    monkeypatch.setattr(live_limits, "assess", lambda provider, data=None: {"limited": provider == "claude"})
    assert hw_run.main(["advise", "--shell", "codex", "--plan-only", "--workdir", str(work), "question"]) == 0
    assert json.loads(capsys.readouterr().out)["advisor"] == "opus-agy"

    data = yaml.safe_load((ROOT / "models.yaml").read_text(encoding="utf-8"))
    reg_path = tmp_path / "models.yaml"
    reg_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(reg_path))
    monkeypatch.setattr(live_limits, "assess", lambda provider, data=None: {"limited": False})
    for mid in ("claude-opus-5-6", "claude-opus-5-5", "claude-opus-5-5-medium", "claude-opus-5-5-high"):
        hw_run.model_registry().set_enabled(mid, False, "off")
    assert hw_run.main(["advise", "--shell", "codex", "--plan-only", "--workdir", str(work), "question"]) == 0
    assert json.loads(capsys.readouterr().out)["advisor"] == "gemini-4-neon"


def test_advise_autodetects_shell_from_env_and_refuses_bad_shell_or_same_vendor(advise_env, monkeypatch, capsys, tmp_path):
    work = tmp_path / "repo"
    work.mkdir()
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("refused advise spawned process"))

    # No shell in env -> refused
    assert hw_run.main(["advise", "--plan-only", "--workdir", str(work), "question"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "refused"

    # Auto-detect AGY from ANTIGRAVITY_CONVERSATION_ID
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "conv-123")
    assert hw_run.main(["advise", "--plan-only", "--workdir", str(work), "question"]) == 0
    assert json.loads(capsys.readouterr().out)["shell"] == "agy"

    # Unknown explicit shell -> argparse/command refusal (rc 2)
    with pytest.raises(SystemExit) as sysexit:
        hw_run.main(["advise", "--shell", "unknown-shell", "question"])
    assert sysexit.value.code == 2

    # Same-vendor explicit --agent is refused across all 3 shells
    for sh, bad_agent in (("agy", "gemini-4-neon"), ("codex", "astra-codex"), ("claude", "opus-claude")):
        args = ["advise", "--shell", sh] + (["--fallback"] if sh == "claude" else [])
        args += ["--agent", bad_agent, "--workdir", str(work), "question"]
        assert hw_run.main(args) == 2
        ref = json.loads(capsys.readouterr().out)
        assert ref["status"] == "refused" and "вендор" in ref["reason"]


@pytest.mark.parametrize("blocks", [[{"blocked": True}], [{}, {"blocked": True}]])
def test_explicit_advisor_refuses_quota_block_without_trying_a_substitute(advise_env, monkeypatch, capsys, tmp_path, blocks):
    work = tmp_path / "repo"
    work.mkdir()
    snapshots = iter(blocks)
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda: next(snapshots))
    monkeypatch.setattr(hw_run.hw_limits, "reason", lambda key, data: "route unavailable" if data else None)
    monkeypatch.setattr(hw_run, "_fallback_plan", lambda *a, **k: pytest.fail("advise requested a substitute"))
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: pytest.fail("blocked advisor reached launch"))
    assert hw_run.main(["advise", "--shell", "codex", "--agent", "opus-claude",
                        "--workdir", str(work), "advice?"]) == 2
    assert "route unavailable" in json.loads(capsys.readouterr().out)["reason"]


@pytest.mark.parametrize("observed", ["claude-opus-5-6", "gpt-6.2-sol"])
def test_codex_advise_checks_actual_model_without_inflating_claude_worker_share(
    advise_env, monkeypatch, capsys, tmp_path, observed,
):
    work = tmp_path / "repo"
    work.mkdir()
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))
    monkeypatch.setattr(
        hw_run, "bwrap_prefix",
        lambda tools, exe, cwd, job, extra=None, timings=None: [str(advise_env / "sandbox")],
    )
    fake(advise_env, "sandbox", f'exec env PATH="{os.environ["PATH"]}" "$@"\n')
    event = {"type": "result", "result": "Use separate module seam.", "session_id": "s-adv-1",
             "is_error": False, "modelUsage": {observed: {}}}
    fake(advise_env, "claude", f"echo '{json.dumps(event)}'\n")
    same_family = observed.startswith("gpt-")
    assert hw_run.main(["advise", "--shell", "codex", "--workdir", str(work), "advice?"]) == int(same_family)
    out = json.loads(capsys.readouterr().out)
    if same_family:
        assert (out["status"], out["reason"], out["answer"], out["cross_family"]) == (
            "failed", "model_mismatch", "", False)
        return
    assert out["status"] == "ok" and out["confinement"] == "bwrap_read_only"
    assert out["mode"] == "review" and out["work_kind"] == "council"
    assert out["review_facts"]["read_only_verified"] is True
    assert out["review_facts"]["vendor_families"] == ["claude"]

    # Exclude advise runs from claude_worker_share (numerator and denominator both 0)
    records = hw_scores.read_records()
    assert any(r.get("kind") == "run" and r.get("work_kind") == "council" for r in records)
    share = hw_scores.claude_worker_share(records)
    assert (share["claude_impl"], share["total_impl"]) == (0, 0)


def test_codex_advise_delivers_prompt_in_argv_tail_not_stdin(advise_env, monkeypatch, capsys, tmp_path):
    """Чеканки #741: совет через codex идёт в review-конфайнменте. Промпт лежит в хвосте argv
    (argv_for), stdin — /dev/null: «Reading additional input from stdin...» — это codex
    досчитывает пустую трубу, а не потерянный промпт. Тест фиксирует доставку как контракт."""
    work = tmp_path / "repo"
    work.mkdir()
    rec = advise_env / "codex-advise-rec"
    rec.mkdir()
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))
    monkeypatch.setattr(hw_run, "bwrap_prefix",
                        lambda tools, exe, cwd, job, extra=None, timings=None: [str(advise_env / "sandbox")])
    fake(advise_env, "sandbox", f'exec env PATH="{os.environ["PATH"]}" "$@"\n')
    fake(advise_env, "codex", '''
        model=""; effort=""; out=""
        while [ $# -gt 0 ]; do
          printf '%s\\0' "$1" >> __REC__/argv
          case "$1" in
            -m) model="$2";;
            -c) case "$2" in model_reasoning_effort=*) effort="${2#model_reasoning_effort=}";; esac;;
            -o) out="$2";;
          esac
          shift
        done
        meta=$(printf '{"type":"session_meta","payload":{"id":"rec-1","cwd":"%s"}}' "$PWD")
        ctx=$(printf '{"type":"turn_context","payload":{"model":"%s","effort":"%s","approval_policy":"never","sandbox_policy":{"type":"read-only","network":"restricted"},"cwd":"%s"}}' "$model" "$effort" "$PWD")
        job=$(dirname "$(dirname "$out")")
        mkdir -p "$job/overlay/0/upper/sessions/2026/11/30"
        printf '%s\\n' "$meta" "$ctx" > "$job/overlay/0/upper/sessions/2026/11/30/rollout-2026-rec-1.jsonl"
        printf 'ADVISE-OK' > "$out"
        printf '%s\\n' '{"type":"thread.started","thread_id":"rec-1"}' \
          '{"type":"item.completed","item":{"type":"agent_message","text":"ADVISE-OK"}}' \
          '{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5}}'
        cat > __REC__/stdin.bin
        wc -c < __REC__/stdin.bin > __REC__/stdin_bytes
    '''.replace("__REC__", str(rec)))
    assert hw_run.main(["advise", "--shell", "claude", "--fallback", "--workdir", str(work), "check design"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok" and out["advisor"] == "astra-codex" and out["cross_family"] is True
    assert out["review_facts"]["read_only_verified"] is True
    argv = [a for a in (rec / "argv").read_bytes().split(b"\0") if a]
    assert b"check design" in argv[-1]  # промпт — в хвосте argv
    assert (rec / "stdin_bytes").read_text().strip() == "0"  # stdin пуст
    command = read(Path(out["job_dir"]), "command.json")
    assert command["stdin"] == "/dev/null" and not command.get("prompt_via")


@pytest.mark.parametrize("text", ["", "  \n\t"])
def test_advise_refuses_empty_prompt_file_before_any_launch(advise_env, monkeypatch, capsys, tmp_path, text):
    """Пустой --prompt-file (#741): советник не запускается с пустым вводом — отказ до песочницы
    и папки задания, с явной причиной."""
    work = tmp_path / "repo"
    work.mkdir()
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text(text, encoding="utf-8")
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("empty prompt reached launch"))
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: pytest.fail("empty prompt reached the sandbox probe"))
    assert hw_run.main(["advise", "--shell", "claude", "--fallback", "--prompt-file", str(prompt_file),
                        "--workdir", str(work)]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "refused"


def test_task_refuses_empty_prompt_file_before_any_launch(advise_env, monkeypatch, capsys, tmp_path):
    """Тот же отказ на маршруте task: guard общий (_prepare_launch), до зонда песочницы."""
    work = tmp_path / "repo"
    work.mkdir()
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("empty prompt reached launch"))
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: pytest.fail("empty prompt reached the sandbox probe"))
    assert hw_run.main(["task", "--json", "--agent", "glm-flash-pi", "--write",
                        "--workdir", str(work), "--prompt-file", str(prompt_file)]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "refused"


def test_builtin_advise_reads_and_refuses_an_empty_prompt_file(advise_env, capsys, tmp_path):
    """Ревью #741 (заметка): встроенный маршрут тоже читает запрос до ответа — пустой
    --prompt-file получает отказ, а не status ok с builtin=true."""
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("", encoding="utf-8")
    assert hw_run.main(["advise", "--shell", "claude", "--prompt-file", str(prompt_file)]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "refused" and "prompt is empty" in out["reason"]
