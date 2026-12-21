"""#664: одна тройка (уровень, источник, причина) на всех путях запуска.

Офлайн: фейковые программы, свой ростер, без сети. Квитанция request.json и оценка
(scores.jsonl) показывают одно и то же решение. max и ultra без явного запроса не появляются.
"""

import datetime as dt
import json
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402
from test_hw_run import plain_env  # noqa: E402, F401
from test_hw_run_premature import REFUSAL, fake_pi_py, git_repo  # noqa: E402
from test_hw_switch import FAKE_PI  # noqa: E402

REASON = "жёсткая задача T-1"
LIMIT = (
    "ActionRequiredError: You've hit your usage limit You've saved $148 on API model usage "
    "this month with Pro. Switch to a different model or set a Spend Limit to continue with "
    "Sonnet. Your usage limits will reset when your monthly cycle ends on 11/25/2026."
)

# путь, запрос, --effort, ожидаемые уровень и источник. Причина — REASON, если --effort был.
CASES = [
    ("direct", "supported", "high", "high", "explicit"),
    ("direct", "unsupported", "ultra", None, None),
    ("direct", "implicit", None, "low", "default"),
    ("premature", "supported", "high", "xhigh", "runner"),
    ("premature", "unsupported", "high", "medium", "runner"),
    ("premature", "implicit", None, "medium", "default"),
    ("ladder", "supported", "high", "high", "explicit"),
    ("ladder", "unsupported", "high", "medium", "runner"),
    ("ladder", "implicit", None, "medium", "default"),
    ("monthly", "supported", "high", "high", "explicit"),
    ("monthly", "unsupported", "ultra", "xhigh", "runner"),
    ("monthly", "implicit", None, "low", "default"),
    ("quota", "supported", "high", "high", "explicit"),
    ("quota", "unsupported", "ultra", "xhigh", "runner"),
    ("quota", "implicit", None, "low", "default"),
    ("switch", "supported", "high", "high", "explicit"),
    ("switch", "unsupported", "max", "high", "runner"),
    ("switch", "implicit", None, "low", "default"),
]


def _efforts(*levels, default=None):
    spec = {"efforts": {level: level for level in levels}}
    if default:
        spec["default_effort"] = default
    return spec


def _pi(agent, model, spec):
    return {
        "id": agent, "can": ["worker", "reviewer"],
        "priority": {"worker": 1, "reviewer": 1},
        "launch": f"pi --model {model}",
        "hw_run": {"cli": "pi", "provider": "prov", "default_model": model, "models": {model: spec}},
    }


def _cursor(agent, model, levels, pool, default=None):
    spec = {"id": model, "efforts": {level: f"{model}-{level}" for level in levels}}
    if default:
        spec["default_effort"] = default
    return {
        "id": agent, "can": ["worker", "reviewer"],
        "priority": {"worker": 1, "reviewer": 1},
        "hw_run": {
            "cli": "cursor-agent", "provider": "cursor", "quota_pool": pool,
            "default_model": model, "models": {model: spec},
        },
    }


def _registry(path, entries):
    seen = {}
    for entry in entries:
        block = entry["hw_run"]
        for key, spec in block["models"].items():
            seen.setdefault(key, set()).add(block["cli"])
            for token in (spec.get("efforts") or {}).values():
                seen.setdefault(str(token), set()).add(block["cli"])
    lines = ["models:"]
    for key, clis in seen.items():
        lines += [f"  {key}:", f"    runtimes: [{', '.join(sorted(clis))}]"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _install(tmp_path, monkeypatch, entries, ladder, fallback):
    data = {"models": entries, "scoring": {"ladder": {"code": ladder}, "fallback": {"code": fallback}}}
    roster = tmp_path / "roster-choice.yaml"
    roster.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    registry = tmp_path / "models-choice.yaml"
    _registry(registry, entries)
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda **_kw: {"available": False, "accounts": []})


def _last_run():
    rows = [row for row in hw_scores.read_records() if row.get("kind") == "run"]
    assert rows, "в оценке нет записи запуска"
    return rows[-1]


def _check(result, level, source, reason):
    request = json.loads((Path(result["job_dir"]) / "request.json").read_text(encoding="utf-8"))
    score = _last_run()
    assert result["status"] == "ok", result.get("reason")
    assert result["effort"] == level and result["effort_source"] == source
    assert result.get("effort_reason") == reason
    assert request["requested_effort"] == level and request["effort"] == level
    assert request["effort_source"] == source and request.get("effort_reason") == reason
    assert score["effort"] == level and score["effort_source"] == source
    assert score.get("effort_reason") == reason
    assert level not in ("max", "ultra") or level == request.get("effort_named")


def _pi_agents():
    return [
        _pi("src-pi", "src-model", _efforts("low", "high", "xhigh", "max")),
        _pi("step-pi", "step-model", _efforts("high", "max")),
        _pi("only-pi", "only-high", _efforts("high")),
        _pi("alt-pi", "alt-model", _efforts("low", "medium")),
        _pi("keep-pi", "keep-model", _efforts("low", "high")),
        _pi("cap-pi", "cap-model", _efforts("low", "max", "ultra", default="ultra")),
        _pi("ridge-pi", "ridge-model", _efforts("low", "medium", "high", "xhigh", "max")),
    ]


def _cursor_agents():
    return [
        _cursor("src-cursor", "src", ("low", "high", "max", "ultra"), "pool-src"),
        _cursor("keep-cursor", "keep", ("low", "high"), "pool-keep"),
        _cursor("cap-cursor", "cap", ("low", "max", "ultra"), "pool-cap", default="ultra"),
        _cursor("ridge-cursor", "ridge", ("low", "high", "xhigh", "max"), "pool-ridge"),
    ]


def _cursor_fake(bin_dir, calls, tokens):
    script = f'''#!{sys.executable}
import json, subprocess, sys
from pathlib import Path
if "--list-models" in sys.argv:
    print("\\n".join(token + " - " + token for token in {tokens!r}))
    sys.exit(0)
calls = Path({str(calls)!r})
history = json.loads(calls.read_text()) if calls.exists() else []
model = sys.argv[sys.argv.index("--model") + 1]
history.append(model)
calls.write_text(json.dumps(history))
if len(history) == 1:
    print({LIMIT!r}, file=sys.stderr)
    sys.exit(1)
subprocess.run(["git", "commit", "-qm", "fake", "--allow-empty"], check=False)
print(json.dumps({{"type": "system", "subtype": "init", "model": model}}))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "Готово."}}))
'''
    path = bin_dir / "cursor-agent"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def _run_pi(bin_dir, tmp_path, agent, model, effort, turns):
    repo = git_repo(tmp_path)
    state, calls = tmp_path / "turns", tmp_path / "calls"
    fake_pi_py(bin_dir, state, calls, turns)
    kwargs = {"task_mode": "implementation", "task_type": "code", "model": model,
              "workdir": repo, "timeout_s": 30, "start_timeout_s": 10}
    if effort is not None:
        kwargs["effort"] = effort
        kwargs["effort_reason"] = REASON
    result = hw_run.run_task(agent, "fix the bug", **kwargs)
    seen = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
    return result, seen


def _switch_run(bin_dir, tmp_path, monkeypatch, effort, target):
    monkeypatch.delenv("HW_RUN_PI_ONESHOT", raising=False)
    monkeypatch.setattr(
        hw_run, "WORKER_ENV_ALLOW",
        hw_run.WORKER_ENV_ALLOW + ("FAKE_PI_DELAY", "FAKE_PI_LOG", "FAKE_PI_TURNS"))
    monkeypatch.setenv("FAKE_PI_DELAY", "0.3")
    monkeypatch.setenv("FAKE_PI_TURNS", "20")
    monkeypatch.setenv("FAKE_PI_LOG", str(tmp_path / "pi.log"))
    pi = bin_dir / "pi"
    pi.write_text(FAKE_PI, encoding="utf-8")
    pi.chmod(0o755)
    box = {}

    def run():
        kwargs = {"timeout_s": 60, "start_timeout_s": 10}
        if effort is not None:
            kwargs["effort"] = effort
            kwargs["effort_reason"] = REASON
        box["result"] = hw_run.run_task("sw-pi", "три коротких хода", **kwargs)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    job = None
    while time.time() < deadline:
        root = hw_run.jobs_root()
        jobs = list(root.glob("job-*")) if root.exists() else []
        if jobs and (jobs[0] / "status.json").exists():
            job = jobs[0]
            break
        time.sleep(0.05)
    assert job is not None, "задание не началось"
    log = tmp_path / "pi.log"
    deadline = time.time() + 10
    while time.time() < deadline:
        if log.exists() and any('"kind": "turn"' in line for line in log.read_text(encoding="utf-8").splitlines()):
            break
        time.sleep(0.05)
    assert hw_run.main(["switch", job.name, "--model-key", target]) == 0
    thread.join(30)
    assert "result" in box
    return box["result"]


def test_default_effort_never_returns_max_or_ultra():
    assert hw_run.default_effort_level({"low": "low", "max": "max", "ultra": "ultra"}) == ("low", None)
    assert hw_run.default_effort_level({"max": "max"}) == (None, None)
    assert hw_run.default_effort_level({"low": "low", "medium": "medium", "max": "max"})[0] == "medium"
    assert hw_run.default_effort_level({"high": "high", "ultra": "ultra"})[0] == "high"


def test_suggest_prints_sole_max_without_a_level(plain_env, tmp_path, monkeypatch, capsys):
    """Модель с единственным уровнем max не советуется как «уровень=max»."""
    entry = _pi("solo-pi", "solo", _efforts("max"))
    _install(tmp_path, monkeypatch, [entry], ["solo"], [])
    assert hw_run.main(["suggest", "--task-type", "code"]) == 0
    out = capsys.readouterr().out
    assert "уровень=max" not in out
    assert "уровень=-" in out and "только явно" in out


@pytest.mark.parametrize("path,ask,effort,level,source", CASES, ids=[f"{p}-{a}" for p, a, *_ in CASES])
def test_effort_triple_is_one_decision(plain_env, tmp_path, monkeypatch, path, ask, effort, level, source):
    reason = REASON if effort is not None else None
    if path == "direct" and ask == "unsupported":
        _install(tmp_path, monkeypatch, _pi_agents(), [], [])
        with pytest.raises(hw_run.HwRunError):
            hw_run.run_task("src-pi", "fix", task_mode="implementation", task_type="code",
                            model="src-model", effort="ultra", workdir=tmp_path, timeout_s=10)
        assert hw_scores.read_records() == []
        return
    if path == "switch":
        entries = [
            _pi("sw-pi", "wide", _efforts("low", "high", "xhigh", "max")),
        ]
        # вторая и третья модели того же агента: смена остаётся внутри sw-pi
        entries[0]["hw_run"]["models"]["only"] = _efforts("high")
        entries[0]["hw_run"]["models"]["cap"] = _efforts("low", "max", "ultra", default="ultra")
        _install(tmp_path, monkeypatch, entries, [], [])
        target = "only" if ask != "implicit" else "cap"
        result = _switch_run(plain_env, tmp_path, monkeypatch, effort, target)
        _check(result, level, source, reason)
        assert result["model_key"] == target
        return
    if path == "quota":
        monkeypatch.setattr(hw_run.hw_limits, "now", lambda: dt.datetime(2026, 11, 6, tzinfo=dt.timezone.utc))
        fallback = "keep-cursor:keep" if ask == "supported" else (
            "ridge-cursor:ridge" if ask == "unsupported" else "cap-cursor:cap")
        entries = _cursor_agents()
        _install(tmp_path, monkeypatch, entries, [], [fallback])
        tokens = [token for entry in entries for spec in entry["hw_run"]["models"].values()
                  for token in spec["efforts"].values()]
        _cursor_fake(plain_env, tmp_path / "cursor-calls", tokens)
        repo = git_repo(tmp_path)
        kwargs = {"task_mode": "implementation", "task_type": "code", "model": "src",
                  "workdir": repo, "timeout_s": 30, "start_timeout_s": 10}
        if effort is not None:
            kwargs["effort"] = effort
            kwargs["effort_reason"] = REASON
        result = hw_run.run_task("src-cursor", "do the task", **kwargs)
        _check(result, level, source, reason)
        if ask == "unsupported":
            request = json.loads((Path(result["job_dir"]) / "request.json").read_text(encoding="utf-8"))
            assert any("не выбраны" in note for note in request.get("warnings") or [])
        return
    commit = ('git add -A && git commit -qm "fix"', "Готово.")
    if path == "direct":
        agent, model, ladder, fallback = ("cap-pi", "cap-model", [], []) if ask == "implicit" else (
            "src-pi", "src-model", [], [])
        turns = [commit]
    elif path == "premature":
        if ask == "supported":
            agent, model, ladder = "src-pi", "src-model", []
        elif ask == "unsupported":
            agent, model, ladder = "step-pi", "step-model", ["step-model", "alt-model"]
        else:
            agent, model, ladder = "cap-pi", "cap-model", ["cap-model", "alt-model"]
        fallback = []
        turns = [("", REFUSAL), commit]
    elif path == "ladder":
        if ask == "supported":
            agent, model, ladder = "only-pi", "only-high", ["only-high", "keep-model"]
        else:
            agent, model, ladder = "only-pi", "only-high", ["only-high", "alt-model"]
        fallback = []
        turns = [("", REFUSAL), commit]
    else:
        agent, model = "src-pi", "src-model"
        fallback = ["keep-pi:keep-model"] if ask == "supported" else (
            ["ridge-pi:ridge-model"] if ask == "unsupported" else ["cap-pi:cap-model"])
        ladder = []
        turns = [commit]
    _install(tmp_path, monkeypatch, _pi_agents(), ladder, fallback)
    if path == "monthly":
        monkeypatch.setattr(hw_run.hw_limits, "reason", lambda key, *_a, **_k: "лимит" if key == "src-model" else None)
    result, seen = _run_pi(plain_env, tmp_path, agent, model, effort, turns)
    _check(result, level, source, reason)
    if ask == "implicit":
        assert level not in ("max", "ultra")
    if path == "monthly" and ask == "unsupported":
        request = json.loads((Path(result["job_dir"]) / "request.json").read_text(encoding="utf-8"))
        assert any("не выбраны" in note for note in request.get("warnings") or [])
    if path in ("premature", "ladder") and ask == "supported":
        assert seen[-1]["thinking"] == level


def test_review_default_is_medium_only_when_the_model_has_it():
    """Замер 10.12.2026: ревью без --effort идёт на medium; у модели без medium — прежнее
    правило #664 (high); implementation и явный уровень не меняются."""
    full = {"low": "low", "medium": "medium", "high": "high", "max": "max"}
    assert hw_run.default_effort_level(full, task_mode="review") == ("medium", None)
    assert hw_run.default_effort_level(full, task_mode="implementation") == ("high", None)
    assert hw_run.default_effort_level(full) == ("high", None)
    assert hw_run.default_effort_level({"low": "l", "high": "h"}, task_mode="review") == ("high", None)
    assert hw_run.effort_choice(None, None, full, task_mode="review")["level"] == "medium"
    assert hw_run.effort_choice("high", None, full, task_mode="review")["level"] == "high"
    assert hw_run.effort_choice(None, None, full, proposed="high", task_mode="review")["level"] == "high"


def test_reviewer_pick_plans_a_risky_review_like_the_launch(monkeypatch):
    """review-pick строит план рискованного ревью с confirmed_only, как запуск: проверяет
    квоту и уровень того маршрута, который запуск выберет (high, рецепт)."""
    seen = []

    def fake_resolve(agent, *args, **kwargs):
        seen.append(kwargs)
        raise hw_run.HwRunError("stop")

    monkeypatch.setattr(hw_run, "resolve_plan", fake_resolve)
    hw_scores.reviewer_refusal("sol-pi", "glm-pi", ["money"])
    hw_scores.reviewer_refusal("sol-pi", "glm-pi", [])
    assert [k.get("confirmed_only") for k in seen] == [True, False]
    assert all(k.get("task_mode") == "review" for k in seen)
