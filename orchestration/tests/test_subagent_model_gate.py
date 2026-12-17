"""Гейт дорогих моделей субагентов (наряд tokens-agents-1010, М1) и допуск.

Пары прогонов плана и решения владельца 10.10:
  (−) бывшие исключения cat-skeptic и code-coroner (сняты 07.12) на opus
      без допуска отклонены; ce-* на opus отклонён; opus-субагент без допуска отклонён;
  (−) поддельный допуск (неверная подпись/поля), истёкший и дважды
      потраченный — отклонены; валидный проходит ровно один раз;
  (−) полный ID claude-opus-*, inherit от родителя на opus, неизвестный
      агент — отклонены; не указана модель — frontmatter агента.

Всё на подложных каталогах агентов и допусков (HW_AGENTS_DIRS,
HW_MODEL_GRANTS_DIR) — живые ~/.claude и state машины не читаются.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GATE = REPO / "hooks" / "subagent_model_gate.py"
GRANT = REPO / "orchestration" / "model_grant.py"


def agent_md(directory: Path, name: str, model: str | None) -> None:
    front = f"---\nname: {name}\nmodel: {model}\n---\n\nтело\n" if model else \
            f"---\nname: {name}\ndescription: без модели\n---\n\nтело\n"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.md").write_text(front, encoding="utf-8")


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """Подложные каталоги: определения агентов и допуски."""
    agents = tmp_path / "agents"
    grants = tmp_path / "grants"
    monkeypatch.setenv("HW_AGENTS_DIRS", str(agents))
    monkeypatch.setenv("HW_MODEL_GRANTS_DIR", str(grants))
    monkeypatch.setenv("CLAUDE_MODEL", "sonnet")  # родитель по умолчанию — не opus
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    return agents, grants


def call(payload, world):
    agents, grants = world
    env = {k: v for k, v in os.environ.items()
           if k not in {"HW_AGENTS_DIRS", "HW_MODEL_GRANTS_DIR", "CLAUDE_MODEL",
                        "ANTHROPIC_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"}}
    env.update({"HW_AGENTS_DIRS": str(agents), "HW_MODEL_GRANTS_DIR": str(grants),
                "CLAUDE_MODEL": os.environ.get("CLAUDE_MODEL", "sonnet")})
    r = subprocess.run([sys.executable, str(GATE)], input=json.dumps(payload),
                       capture_output=True, text=True, env=env, timeout=30)
    assert "Traceback" not in r.stderr, r.stderr[-300:]
    assert r.returncode == 0
    return r.stdout


def agent_call(subagent_type=None, model=None, world=None, resume=None, extra=None):
    tool_input = dict(extra or {})
    if subagent_type is not None:
        tool_input["subagent_type"] = subagent_type
    if model is not None:
        tool_input["model"] = model
    if resume is not None:
        tool_input["resume"] = resume
    payload = {"hook_event_name": "PreToolUse", "session_id": "s1",
               "cwd": str(world[0].parent), "tool_name": "Agent",
               "tool_input": tool_input}
    return call(payload, world)


def deny_reason(out: str) -> str:
    decision = json.loads(out)  # JSON отказа цел
    spec = decision["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse"
    assert spec["permissionDecision"] == "deny"
    return spec["permissionDecisionReason"]


def issue_grant(world, task="t1", model="opus", agent="", hours=4):
    env = {**os.environ, "HW_MODEL_GRANTS_DIR": str(world[1])}
    r = subprocess.run([sys.executable, str(GRANT), "issue", "--task", task,
                        "--model", model, "--agent", agent, "--hours", str(hours)],
                       capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


# --- исключения сняты 07.12.2026 ---

def test_retired_exceptions_need_grant_on_opus(world):
    """(−) cat-skeptic и code-coroner больше не проходят на opus без допуска."""
    for name in ("cat-skeptic", "code-coroner"):
        agent_md(world[0], name, "opus")
        assert "отклонена" in deny_reason(agent_call(name, "opus", world=world)), name


def test_ce_agent_on_opus_denied(world):
    """(−) ce-* на opus без допуска отклонён (определение есть, исключения нет)."""
    agent_md(world[0], "ce-reviewer", "inherit")
    out = agent_call("ce-reviewer", "opus", world=world)
    assert "отклонена" in deny_reason(out)


def test_opus_subagent_without_grant_denied(world):
    """(−) обычный субагент на opus без допуска отклонён."""
    agent_md(world[0], "helper", "sonnet")
    assert "отклонена" in deny_reason(agent_call("helper", "opus", world=world))


# --- разобранная модель: алиасы, полные ID, inherit, frontmatter, resume ---

def test_full_model_id_claude_opus_denied(world):
    """(−) полный ID вида claude-opus-* отклонён без допуска."""
    agent_md(world[0], "helper", "sonnet")
    out = agent_call("helper", "claude-opus-4-5-20251001", world=world)
    assert "отклонена" in deny_reason(out)


def test_sonnet_and_haiku_pass(world):
    """(−) sonnet/haiku (алиасы и полные ID) — не дорогие, проходят."""
    agent_md(world[0], "helper", "sonnet")
    for model in ("sonnet", "haiku", "claude-sonnet-4-5"):
        assert agent_call("helper", model, world=world) == ""


def test_inherit_from_opus_parent_denied(world, monkeypatch):
    """(−) inherit от родителя на Opus = отказ для субагента."""
    agent_md(world[0], "helper", "inherit")
    monkeypatch.setenv("CLAUDE_MODEL", "opus")
    out = agent_call("helper", "inherit", world=world)
    assert "отклонена" in deny_reason(out)


def test_inherit_from_sonnet_parent_passes(world):
    """(+) inherit от родителя на sonnet проходит."""
    agent_md(world[0], "helper", "inherit")
    assert agent_call("helper", "inherit", world=world) == ""


def test_unspecified_model_resolved_from_frontmatter(world):
    """(−) модель не указана — разбирается frontmatter агента (opus → отказ)."""
    agent_md(world[0], "heavy", "opus")
    out = agent_call("heavy", None, world=world)
    assert "отклонена" in deny_reason(out)


def test_unspecified_model_sonnet_frontmatter_passes(world):
    """(+) модель не указана, frontmatter sonnet — проходит."""
    agent_md(world[0], "light", "sonnet")
    assert agent_call("light", None, world=world) == ""


def test_unknown_agent_denied(world):
    """(−) неизвестный агент (определения нет) — отказ."""
    out = agent_call("ghost-agent", None, world=world)
    assert "Неизвестный субагент" in deny_reason(out)


def test_generalpurpose_default_env_model_passes(world, monkeypatch):
    """(+) general-purpose без модели: умолчание из CLAUDE_CODE_SUBAGENT_MODEL."""
    monkeypatch.setenv("CLAUDE_CODE_SUBAGENT_MODEL", "haiku")
    assert agent_call("general-purpose", None, world=world) == ""


def test_resume_without_type_reads_subagent_transcript(world):
    """(+) resume/follow-up без типа: модель из транскрипта субагента."""
    agent_md(world[0], "light", "sonnet")
    transcript_dir = world[0].parent / "session" / "subagents"
    transcript_dir.mkdir(parents=True)
    (transcript_dir / "agent-abc.jsonl").write_text(json.dumps({
        "type": "assistant",
        "message": {"role": "assistant", "model": "sonnet", "content": []}}) + "\n",
        encoding="utf-8")
    payload = {"hook_event_name": "PreToolUse", "session_id": "s1",
               "cwd": str(world[0].parent), "tool_name": "Agent",
               "transcript_path": str(world[0].parent / "session" / "main.jsonl"),
               "tool_input": {"resume": "abc", "prompt": "продолжай"}}
    assert call(payload, world) == ""


def test_resume_unknown_denied(world):
    """(−) resume без типа и без читаемого транскрипта — отказ."""
    out = agent_call(None, None, world=world, resume="missing")
    assert "Неизвестный субагент" in deny_reason(out)


# --- допуск: подпись, срок, атомарный расход, аудит ---

def test_valid_grant_passes_exactly_once(world):
    """(+) валидный допуск проходит ровно один раз, второй — отказ; аудит."""
    agent_md(world[0], "helper", "sonnet")
    path = Path(issue_grant(world, task="lane-x", model="opus", agent="helper"))
    assert path.exists() and (world[1] / ".key").exists()
    assert agent_call("helper", "opus", world=world) == ""
    consumed = list((world[1] / "consumed").glob("*.json"))
    assert len(consumed) == 1, "допуск перемещён в consumed/"
    assert "отклонена" in deny_reason(agent_call("helper", "opus", world=world))
    log = (world[1] / "grants.log").read_text(encoding="utf-8")
    assert "GRANT_USED" in log and "lane-x" in log


def test_forged_signature_denied(world):
    """(−) поддельный допуск (подпись не сходится) — отказ и не тратится."""
    agent_md(world[0], "helper", "sonnet")
    path = Path(issue_grant(world))
    grant = json.loads(path.read_text(encoding="utf-8"))
    grant["sig"] = "0" * 64
    path.write_text(json.dumps(grant), encoding="utf-8")
    assert "отклонена" in deny_reason(agent_call("helper", "opus", world=world))
    assert path.exists(), "поддельный файл не расходуется"


def test_missing_fields_denied(world):
    """(−) допуск без обязательных полей — отказ."""
    agent_md(world[0], "helper", "sonnet")
    path = Path(issue_grant(world))
    grant = json.loads(path.read_text(encoding="utf-8"))
    del grant["expires"]
    grant["sig"] = "0" * 64
    path.write_text(json.dumps(grant), encoding="utf-8")
    assert "отклонена" in deny_reason(agent_call("helper", "opus", world=world))


def test_expired_grant_denied(world):
    """(−) допуск с истёкшим сроком — отказ."""
    agent_md(world[0], "helper", "sonnet")
    issue_grant(world, hours=-1)
    assert "отклонена" in deny_reason(agent_call("helper", "opus", world=world))


def test_fable_needs_grant(world):
    """(−) fable дорогая для всех: допуск обязателен."""
    agent_md(world[0], "helper", "opus")
    out = agent_call("helper", "fable", world=world)
    assert "отклонена" in deny_reason(out)


def test_issue_script_writes_overrides_log(world, monkeypatch, tmp_path):
    """(+) выдача пишет строку в overrides.log (lane-стиль)."""
    log = tmp_path / "overrides.log"
    monkeypatch.setenv("OVERRIDES_LOG", str(log))
    issue_grant(world, task="lane-y", model="opus")
    text = log.read_text(encoding="utf-8")
    assert "GRANT_ISSUED" in text and "lane-y" in text and "model=opus" in text


def test_broken_input_is_silent(world):
    """(−) неразобранный вход — rc 0, пусто, без трейсбека."""
    agents, grants = world
    env = {**os.environ, "HW_AGENTS_DIRS": str(agents), "HW_MODEL_GRANTS_DIR": str(grants)}
    r = subprocess.run([sys.executable, str(GATE)], input="это не json {{{",
                       capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0 and r.stdout == ""


# --- возврат attempt 1: треды PR #328 (codex) ---

def test_frontmatter_quoted_inherit_is_inherit(world, monkeypatch):
    """(−) model: "inherit" в кавычках — это inherit: родитель opus = отказ."""
    agents, _ = world
    agent_md(agents, "quoted-inh", '"inherit"')
    monkeypatch.setenv("CLAUDE_MODEL", "opus")
    out = agent_call("quoted-inh", None, world=world)
    assert "Дорогая модель субагента отклонена" in deny_reason(out)


def test_frontmatter_quoted_inherit_cheap_parent_passes(world, monkeypatch):
    """(+) тот же агент при дешёвом родителе — проходит (не литерал-модель)."""
    agents, _ = world
    agent_md(agents, "quoted-inh", '"inherit"')
    monkeypatch.setenv("CLAUDE_MODEL", "sonnet")
    assert agent_call("quoted-inh", None, world=world) == ""


def test_scoped_grant_not_consumed_by_other_agent(world):
    """(−) допуск с --agent helper не тратится чужим агентом: отказ, файл цел."""
    agents, grants = world
    agent_md(agents, "helper", "sonnet")
    agent_md(agents, "other", "sonnet")
    path = Path(issue_grant(world, task="lane-x", model="opus", agent="helper"))
    assert "отклонена" in deny_reason(agent_call("other", "opus", world=world))
    assert path.exists(), "чужой агент не расходует скоуп-допуск"
    # сам адресат тратит его ровно один раз
    assert agent_call("helper", "opus", world=world) == ""
    assert not path.exists() and list((grants / "consumed").glob("*.json"))


def test_scoped_grant_denies_untyped_resume(world):
    """(−) resume без типа против скоуп-допуска — отказ, не трата."""
    agents, grants = world
    agent_md(agents, "helper", "sonnet")
    path = Path(issue_grant(world, task="lane-x", model="opus", agent="helper"))
    out = agent_call(None, "opus", world=world, resume="orphan")
    assert "отклонена" in deny_reason(out) and path.exists()


def test_plugin_agent_dirs_discovered(tmp_path, monkeypatch):
    """(+) плагинные agents/ разворачиваются из корня плагинов, а не как литерал."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_gate_mod", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake_home = tmp_path / "home"
    claude = fake_home / ".claude"
    direct = claude / "plugins" / "direct" / "agents"
    cached = claude / "plugins" / "cache" / "plugin-one" / "1.0.0" / "agents"
    direct.mkdir(parents=True)
    cached.mkdir(parents=True)
    claude.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("HW_AGENTS_DIRS", raising=False)
    dirs = mod.agent_dirs(str(tmp_path / "proj"))
    assert direct in dirs and cached in dirs
    plugins = [d for d in dirs if "plugins" in d.parts]
    assert plugins and all(d.is_dir() and d.name == "agents" for d in plugins)
