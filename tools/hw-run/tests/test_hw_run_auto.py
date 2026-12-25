"""`hw-run task --agent auto`: выбор связки (агент, модель, уровень) тем же механизмом, что
печатает `hw-run suggest` (suggest_choice), и квитанция выбора `selection` в request.json /
result.json / status.json — для auto и для явного --agent.

Офлайн: вымышленный ростер с лестницей scoring.ladder, фейковый pi, записи оценок — вердикты.
Каждый тест — отрицательный контроль против origin/main: там `auto` — неизвестный агент
roster, поэтому сообщения отказа сверяются по тексту, а не только по классу.
"""

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402
from test_hw_run import plain_env, read  # noqa: E402, F401
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)
from test_hw_run_premature import COMMIT_TURN, REFUSAL, fake_pi_py, git_repo  # noqa: E402

ROSTER = """
models:
  - id: a1
    can: [worker, reviewer]
    priority: {worker: 1}
    hw_run:
      cli: pi
      provider: prov
      default_model: m1
      models:
        m1:
          efforts: {low: low, high: high}
  - id: a2
    can: [worker]
    priority: {worker: 2}
    hw_run:
      cli: pi
      provider: prov2
      default_model: m2
      models:
        m2:
          efforts: {low: low, high: high}
  - id: solo
    can: [worker]
    priority: {worker: 3}
    hw_run:
      cli: pi
      provider: prov3
      default_model: solo-model
      models:
        solo-model:
          efforts: {low: low, max: max, ultra: ultra}
scoring:
  min_samples: 5
  threshold: 0.7
  half_life_days: 14
  ladder:
    code: [m1, m2, solo-model]
  fallback:
    code: []
"""

REVIEWER_ONLY_ROSTER = """
models:
  - id: keeper
    can: [reviewer]
    hw_run:
      cli: pi
      provider: prov
      default_model: kept
      models:
        kept:
          efforts: {low: low, high: high}
scoring:
  min_samples: 5
  threshold: 0.7
  half_life_days: 14
  ladder:
    code: [kept]
  fallback:
    code: []
"""


def _registry(path: Path, roster: str) -> Path:
    seen: dict[str, set] = {}
    for entry in yaml.safe_load(roster)["models"]:
        block = entry.get("hw_run") or {}
        for key, spec in (block.get("models") or {}).items():
            seen.setdefault(key, set()).add(block["cli"])
            for token in ((spec or {}).get("efforts") or {}).values():
                seen.setdefault(str(token), set()).add(block["cli"])
    lines = ["models:"]
    for key, clis in seen.items():
        lines += [f"  {key}:", f"    runtimes: [{', '.join(sorted(clis))}]"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def auto_env(plain_env, tmp_path, monkeypatch):
    """Ростер с лестницей, реестр, отдельное состояние оценок, снимок лимитов без окон."""
    roster = tmp_path / "roster-auto.yaml"
    roster.write_text(ROSTER, encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(_registry(tmp_path / "models-auto.yaml", ROSTER)))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setattr(hw_run.live_limits, "snapshot",
                        lambda **_kw: {"available": False, "accounts": []})
    return plain_env


@pytest.fixture
def calls_path(tmp_path):
    return tmp_path / "auto-calls"


def _seed_verdicts(agent, model, effort, verdict, n):
    for i in range(n):
        hw_scores.append_record({"ts": time.time(), "kind": "verdict", "job_id": f"job-{agent}-{i}",
                                 "chain": None, "repo": "proj", "agent": agent, "model": model,
                                 "effort": effort, "task_type": "code", "verdict": verdict,
                                 "owner": None})


def _read_calls(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _run_auto(env, tmp_path, calls, **overrides):
    repo = git_repo(tmp_path)
    fake_pi_py(env, tmp_path / "auto-turns", calls, [COMMIT_TURN])
    kwargs = {"task_mode": "implementation", "workdir": repo, "timeout_s": 30, "start_timeout_s": 10}
    kwargs.update(overrides)
    return hw_run.run_task(hw_run.AUTO_AGENT_ID, "fix the bug", **kwargs)


def test_auto_selects_suggest_bundle_and_writes_selection(auto_env, tmp_path, calls_path, capsys):
    """Без записей оценок авто берёт голову лестницы (та же связка, что hw-run suggest) и
    пишет selection в request.json, result.json и status.json; одна строка «выбор: …» в stderr."""
    result = _run_auto(auto_env, tmp_path, calls_path)
    assert result["status"] == "ok", result.get("reason")
    assert result["agent"] == "a1" and result["model_key"] == "m1"
    # уровень — как у подсказки для code (#664: high), источник — runner, не explicit
    assert result["effort"] == "high" and result["effort_source"] == "runner"
    job = Path(result["job_dir"])
    selection = read(job, "request.json")["selection"]
    assert selection["source"] == "auto" and selection["task_type"] == "code"
    assert selection["candidate"] == {"agent": "a1", "model": "m1", "effort": "high"}
    assert selection["launched"] == {"agent": "a1", "model": "m1", "effort": "high"}
    assert selection["below_threshold"] is False and selection["diverged_because"] is None
    assert "мало данных" in selection["why"]
    # итог собирается из неизменяемой квитанции + записи фактических запусков:
    # одна попытка — attempts из одного элемента, final — её связка
    launched = selection["launched"]
    assert read(job, "result.json")["selection"] == {
        **selection, "attempts": [{**launched, "reason": None}], "final": launched}
    assert read(job, "status.json")["selection"]["launched"] == launched
    assert "выбор: auto → a1/m1/high" in capsys.readouterr().err
    rows = [r for r in hw_scores.read_records() if r.get("kind") == "run"]
    assert rows and rows[-1]["agent"] == "a1" and rows[-1]["model"] == "m1"


def test_auto_explicit_effort_wins(auto_env, tmp_path, calls_path):
    """Явный --effort low при auto сохраняется: запуск идёт на нём, а не на уровне подсказки;
    квитанция называет кандидата и причину расхождения (контроль регрессии effort_choice)."""
    result = _run_auto(auto_env, tmp_path, calls_path, effort="low", effort_reason="дешёвая проба")
    assert result["status"] == "ok", result.get("reason")
    assert result["effort"] == "low" and result["effort_source"] == "explicit"
    assert _read_calls(calls_path)[0]["thinking"] == "low"
    selection = read(Path(result["job_dir"]), "request.json")["selection"]
    assert selection["candidate"] == {"agent": "a1", "model": "m1", "effort": "high"}
    assert selection["launched"]["effort"] == "low"
    assert "явный --effort low" in selection["diverged_because"]
    result_selection = read(Path(result["job_dir"]), "result.json")["selection"]
    assert result_selection["launched"] == selection["launched"]
    assert result_selection["attempts"] == [{**selection["launched"], "reason": None}]
    assert result_selection["final"] == selection["launched"]


def test_auto_without_explicit_effort_never_takes_premium(auto_env, tmp_path, monkeypatch):
    """Модель с low/max/ultra: без явного запроса авто не поднимается выше low — верхние
    уровни появляются только явным --effort."""
    repo = git_repo(tmp_path)
    calls = tmp_path / "solo-calls"
    fake_pi_py(auto_env, tmp_path / "solo-turns", calls, [COMMIT_TURN])
    roster = yaml.safe_load(ROSTER)
    roster["scoring"]["ladder"]["code"] = ["solo-model"]
    path = tmp_path / "roster-solo.yaml"
    path.write_text(yaml.safe_dump(roster, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(path))
    result = hw_run.run_task(hw_run.AUTO_AGENT_ID, "fix the bug", task_mode="implementation",
                             workdir=repo, timeout_s=30, start_timeout_s=10)
    assert result["status"] == "ok", result.get("reason")
    assert result["effort"] == "low" and result["effort"] not in ("max", "ultra")
    selection = read(Path(result["job_dir"]), "request.json")["selection"]
    assert selection["candidate"]["effort"] == "low"
    assert _read_calls(calls)[0]["thinking"] == "low"


def test_auto_all_candidates_cut_refuses_without_a_job(auto_env, tmp_path, monkeypatch, capsys):
    """Единственная модель лестницы — у проверяющего (роль reviewer): допустимых кандидатов
    нет, задание не стартует (rc 2), отказ называет причину и список отсечённых; ни папки,
    ни записи."""
    roster = tmp_path / "roster-kept.yaml"
    roster.write_text(REVIEWER_ONLY_ROSTER, encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    repo = git_repo(tmp_path)
    fake_pi_py(auto_env, tmp_path / "kept-turns", tmp_path / "kept-calls", [COMMIT_TURN])
    code = hw_run.main(["task", "--agent", "auto", "--task-mode", "implementation",
                        "--workdir", str(repo), "fix the bug"])
    assert code == 2
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["status"] == "refused"
    assert "отсечены" in refusal["reason"] and "нет роли worker" in refusal["reason"]
    assert not list(hw_run.jobs_root().glob("job-*"))
    assert hw_scores.read_records() == []


def test_auto_below_threshold_launches_strongest(auto_env, tmp_path, calls_path, capsys):
    """Оценки всех ступеней ниже порога: авто стартует сильнейшую связку (последнюю лестницы),
    в квитанции below_threshold=true и одна строка предупреждения в stderr."""
    _seed_verdicts("a1", "m1", "high", "return", 5)
    _seed_verdicts("a2", "m2", "high", "return", 5)
    _seed_verdicts("solo", "solo-model", "low", "return", 5)
    result = _run_auto(auto_env, tmp_path, calls_path)
    assert result["status"] == "ok", result.get("reason")
    assert result["agent"] == "solo" and result["model_key"] == "solo-model"
    selection = read(Path(result["job_dir"]), "request.json")["selection"]
    assert selection["below_threshold"] is True
    assert selection["candidate"] == {"agent": "solo", "model": "solo-model", "effort": "low"}
    assert "сильнейшая" in selection["why"]
    assert "ниже порога" in capsys.readouterr().err


def test_explicit_agent_behaves_as_before_with_explicit_selection(auto_env, tmp_path, calls_path):
    """Явный --agent: поведение прежнее, квитанция выбора — тот же формат с source=explicit
    и пустым кандидатом."""
    repo = git_repo(tmp_path)
    fake_pi_py(auto_env, tmp_path / "plain-turns", calls_path, [COMMIT_TURN])
    result = hw_run.run_task("a1", "fix the bug", task_mode="implementation", workdir=repo,
                             timeout_s=30, start_timeout_s=10)
    assert result["status"] == "ok", result.get("reason")
    assert result["agent"] == "a1" and result["model_key"] == "m1" and result["effort"] == "high"
    selection = read(Path(result["job_dir"]), "request.json")["selection"]
    assert selection["source"] == "explicit" and selection["candidate"] is None
    assert selection["launched"] == {"agent": "a1", "model": "m1", "effort": "high"}
    assert selection["below_threshold"] is False and selection["diverged_because"] is None
    launched = selection["launched"]
    assert read(Path(result["job_dir"]), "result.json")["selection"] == {
        **selection, "attempts": [{**launched, "reason": None}], "final": launched}


@pytest.mark.parametrize("flags", [
    ["--task-mode", "review"],
    [],
])
def test_auto_review_mode_refuses_with_a_hint(auto_env, tmp_path, capsys, flags):
    """auto — только правки: режим review (явный или умолчание) отказывает до всего с
    подсказкой review-pick/hw-review; папки задания и записи не появляются."""
    repo = git_repo(tmp_path)
    code = hw_run.main(["task", "--agent", "auto", *flags, "--workdir", str(repo), "fix the bug"])
    assert code == 2
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["status"] == "refused"
    assert "review-pick" in refusal["reason"]
    assert not list(hw_run.jobs_root().glob("job-*"))
    assert hw_scores.read_records() == []


def test_auto_model_flag_refuses(auto_env, tmp_path, capsys):
    repo = git_repo(tmp_path)
    code = hw_run.main(["task", "--agent", "auto", "--task-mode", "implementation",
                        "--model", "m2", "--workdir", str(repo), "fix the bug"])
    assert code == 2
    refusal = json.loads(capsys.readouterr().out)
    assert "--model" in refusal["reason"]


def test_auto_plan_only_shows_selection_without_job_or_quota(auto_env, tmp_path, monkeypatch, capsys):
    """--plan-only с auto: предварительный выбор в журнале плана; ни процесса, ни песочницы,
    ни чистки записей, ни проверки занятости, ни папки задания, ни записи оценки."""
    repo = git_repo(tmp_path)  # до запретов: git_repo сам запускает git через subprocess
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("CLI started"))
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: pytest.fail("sandbox probed"))
    monkeypatch.setattr(hw_run, "_daily_prune", lambda: pytest.fail("old jobs pruned"))
    monkeypatch.setattr(hw_run, "_busy_task_or_folder", lambda **k: pytest.fail("admission checked"))
    code = hw_run.main(["task", "--agent", "auto", "--task-mode", "implementation",
                        "--plan-only", "--json", "--workdir", str(repo), "TASK-TEXT"])
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["argv"][0] == "pi" and plan["argv"][-1].endswith(
        hw_run.worker_task_text("TASK-TEXT", "implementation"))
    selection = plan["journal"]["selection"]
    assert selection["source"] == "auto"
    assert selection["candidate"] == {"agent": "a1", "model": "m1", "effort": "high"}
    assert selection["launched"] == {"agent": "a1", "model": "m1", "effort": "high"}
    assert not list(hw_run.jobs_root().glob("job-*"))
    assert not hw_run.jobs_root().exists()
    assert hw_scores.read_records() == []


def test_running_status_keeps_selection(auto_env, tmp_path, calls_path, monkeypatch):
    """Ревью #797 (блокирующее 1): публикация running после запуска процесса не теряет
    квитанцию выбора, записанную в starting. Точка наблюдения — стартовое событие доски:
    оно идёт сразу после записи running тем же потоком."""
    observed: list[dict] = []

    def _capture(job, *, start=None, **_kw):
        if start is not None:
            observed.append(read(job, "status.json"))

    monkeypatch.setattr(hw_run, "_board_event", _capture)
    result = _run_auto(auto_env, tmp_path, calls_path)
    assert result["status"] == "ok", result.get("reason")
    running = [s for s in observed if s.get("state") == "running"]
    assert running, observed  # событие старта увидено и статус в нём — running
    assert running[0]["selection"] == read(Path(result["job_dir"]), "request.json")["selection"]
    assert running[0]["selection"]["launched"] == {"agent": "a1", "model": "m1", "effort": "high"}


def test_premature_retry_selection_keeps_first_launch(auto_env, tmp_path, calls_path):
    """Ревью #797 (блокирующее 2, круг 1): квитанция выбора не переписывается повтором. Явный
    --effort low при auto: попытка 1 на low кончилась premature_finish, повтор на high
    коммитит — launched остаётся связкой первого запуска (low, как в request.json),
    повторы — списком attempts с причиной, final — фактическая связка итога; attempts/final
    живут только в итоге (result.json/итоговый status.json), request.json хранит
    неизменяемую часть без них."""
    repo = git_repo(tmp_path)
    fake_pi_py(auto_env, tmp_path / "auto-turns", calls_path, [("", REFUSAL), COMMIT_TURN])
    result = hw_run.run_task(hw_run.AUTO_AGENT_ID, "fix the bug", task_mode="implementation",
                             workdir=repo, effort="low", timeout_s=30, start_timeout_s=10)
    assert result["status"] == "ok", result.get("reason")
    assert _read_calls(calls_path) == [
        {"n": 1, "model": "m1", "thinking": "low"},
        {"n": 2, "model": "m1", "thinking": "high"},
    ]
    job = Path(result["job_dir"])
    selection = result["selection"]
    assert selection["launched"] == {"agent": "a1", "model": "m1", "effort": "low"}
    assert [a["effort"] for a in selection["attempts"]] == ["low", "high"]
    assert selection["attempts"][0]["agent"] == "a1" and selection["attempts"][0]["reason"] is None
    assert selection["attempts"][1]["reason"] == "premature_finish"
    assert selection["final"] == {"agent": "a1", "model": "m1", "effort": "high"}
    assert "явный --effort low" in selection["diverged_because"]
    request_selection = read(job, "request.json")["selection"]
    assert request_selection == {key: selection[key] for key in (
        "source", "task_type", "candidate", "launched", "why", "below_threshold", "diverged_because")}
    assert "attempts" not in request_selection and "final" not in request_selection
    assert read(job, "result.json")["selection"] == selection
    assert read(job, "status.json")["selection"] == selection




def test_suggest_choice_detail_reports_below_threshold_and_skips(auto_env, tmp_path, monkeypatch):
    """detail из suggest_choice: ниже порога — флаг; модели без агента — строки причин
    (тот же список попадает в отказ C5)."""
    detail: dict = {}
    (agent, model, effort), _reason = hw_scores.suggest_choice("code", detail=detail)
    assert (agent, model, effort) == ("a1", "m1", "high") and detail["below_threshold"] is False
    roster = tmp_path / "roster-detail.yaml"
    roster.write_text(REVIEWER_ONLY_ROSTER, encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    detail = {}
    with pytest.raises(hw_scores.ScoresError, match="отсечены") as exc:
        hw_scores.suggest_choice("code", detail=detail)
    assert "нет роли worker" in str(exc.value)


# --- ревью #797, круг 3: квитанция выбора при сбоях запуска и гибели раннера ------------------------


def _hold_slot(jobs: Path, monkeypatch) -> None:
    """Держатель слота на аккаунте prov (a1) + предел 1: новый старт ждёт свободного слота."""
    holder = jobs / "job-busy-0"
    # корень заданий явно 0700: parents=True дал бы 0755 под umask 022 CI, и hw-run отказал бы в запуске
    jobs.mkdir(mode=0o700, parents=True, exist_ok=True)
    holder.mkdir(mode=0o700)
    hw_run.write_json(holder / "status.json", {
        "state": "running", "pid": 88001, "pid_start": 0,
        "runner_pid": 88001, "runner_start": 0, "started_at": time.time()})
    hw_run.write_json(holder / "request.json", {
        "agent": "a1", "provider": "prov", "task_mode": "review",
        "workdir": str(jobs.parent / "other-job")})
    monkeypatch.setenv("HW_RUN_PROV_CONCURRENT", "1")
    monkeypatch.setattr(hw_run, "process_alive",
                        lambda pid, *a, **k: pid == 88001 or pid == os.getpid())


def test_slot_timeout_status_keeps_selection(auto_env, tmp_path, calls_path, monkeypatch):
    """Ревью #797 (блокирующее 1): тайм-аут слота провайдера пишет status.json через ту же
    единую запись — квитанция выбора не стирается (на prev-rev прямая запись её теряла)."""
    _hold_slot(hw_run.jobs_root(), monkeypatch)
    result = _run_auto(auto_env, tmp_path, calls_path, start_timeout_s=0.2)
    assert result["status"] == "failed" and result["reason"] == "provider_slot_timeout"
    job = Path(result["job_dir"])
    selection = read(job, "request.json")["selection"]
    # ноль фактических запусков: итоговый статус несёт квитанцию с пустым attempts
    assert read(job, "status.json")["selection"] == {**selection, "attempts": []}
    assert selection["launched"] == {"agent": "a1", "model": "m1", "effort": "high"}


def test_cancel_during_slot_wait_keeps_selection(auto_env, tmp_path, calls_path, monkeypatch):
    """Ревью #797 (блокирующее 1): отмена во время ожидания слота пишет cancelled-статус
    без потери квитанции (тот же прямой сброс, что у тайм-аута слота)."""
    _hold_slot(hw_run.jobs_root(), monkeypatch)
    cancelled = {"flag": False}
    monkeypatch.setattr(hw_run, "_provider_slot_sleep", lambda step: cancelled.update(flag=True))
    monkeypatch.setattr(hw_run, "_launch_cancelled", lambda job: cancelled["flag"])
    result = _run_auto(auto_env, tmp_path, calls_path)
    assert result["status"] == "failed" and result["reason"] == "cancelled"
    job = Path(result["job_dir"])
    status = read(job, "status.json")
    assert status["state"] == "cancelled"
    assert status["selection"] == {**read(job, "request.json")["selection"], "attempts": []}


def test_cancel_after_retry_request_keeps_receipt_honest(auto_env, tmp_path, calls_path, monkeypatch):
    """Ревью #797 (блокирующее 2): отмена после обновления request.json для повтора, но до
    запуска его процесса: request.json — без несостоявшегося повтора (без attempts/final),
    result и status — только фактически стартовавшая попытка 1."""
    repo = git_repo(tmp_path)
    fake_pi_py(auto_env, tmp_path / "auto-turns", calls_path, [("", REFUSAL), COMMIT_TURN])
    state = {"requests": 0}
    real_write = hw_run.write_json

    def spy(path, data):
        real_write(path, data)
        if path.name == "request.json":
            state["requests"] += 1  # вторая запись — обновление для повтора

    monkeypatch.setattr(hw_run, "write_json", spy)
    monkeypatch.setattr(hw_run, "_cancelled", lambda job: state["requests"] >= 2)
    result = hw_run.run_task(hw_run.AUTO_AGENT_ID, "fix the bug", task_mode="implementation",
                             workdir=repo, effort="low", timeout_s=30, start_timeout_s=10)
    assert result["status"] == "failed" and result["reason"] == "cancelled"
    assert [c["n"] for c in _read_calls(calls_path)] == [1]  # повтор не стартовал
    job = Path(result["job_dir"])
    request_selection = read(job, "request.json")["selection"]
    assert "attempts" not in request_selection and "final" not in request_selection
    assert request_selection["launched"] == {"agent": "a1", "model": "m1", "effort": "low"}
    result_selection = read(job, "result.json")["selection"]
    assert [a["effort"] for a in result_selection["attempts"]] == ["low"]
    assert result_selection["final"] == {"agent": "a1", "model": "m1", "effort": "low"}
    assert read(job, "status.json")["selection"] == result_selection
    assert result["selection"] == result_selection


def test_starting_published_after_request_receipt(auto_env, tmp_path, calls_path, monkeypatch):
    """Ревью #797 (блокирующее 3): request.json с квитанцией записан раньше первой записи
    статуса — момент публикации starting видит квитанцию на диске (на prev-rev порядок был
    обратный: окно между starting и request.json теряло квитанцию при гибели раннера)."""
    observed = {}
    real_write = hw_run.write_json

    def spy(path, data):
        if path.name == "status.json" and isinstance(data, dict) and data.get("state") == "starting":
            request = path.parent / "request.json"
            observed["request_first"] = request.is_file()
            if request.is_file():
                with contextlib.suppress(OSError, ValueError):
                    observed["selection"] = json.loads(
                        request.read_text(encoding="utf-8")).get("selection")
        return real_write(path, data)

    monkeypatch.setattr(hw_run, "write_json", spy)
    result = _run_auto(auto_env, tmp_path, calls_path)
    assert result["status"] == "ok", result.get("reason")
    assert observed["request_first"] is True
    assert observed["selection"]["launched"] == {"agent": "a1", "model": "m1", "effort": "high"}


def test_restore_after_death_before_first_launch_uses_request(auto_env, tmp_path):
    """После starting восстановление берёт выбор из request даже без selection в статусе."""
    job = hw_run.jobs_root() / "job-20260101T000000-deadfirst"
    job.mkdir(mode=0o700, parents=True)
    selection = {"source": "explicit", "task_type": "code", "candidate": None,
                 "launched": {"agent": "a1", "model": "m1", "effort": "high"},
                 "why": None, "below_threshold": False, "diverged_because": None}
    dead = subprocess.Popen(["true"])
    dead.wait()
    hw_run.write_json(job / "request.json", {"selection": selection})
    hw_run.write_json(job / "status.json", {"state": "starting", "runner_pid": dead.pid})
    status = hw_run.job_status(job)
    assert status["state"] == "lost"
    assert status["selection"] == {**selection, "attempts": []}
    assert read(job, "result.json")["selection"] == status["selection"]


def test_restore_after_death_before_request_keeps_selection(auto_env, tmp_path):
    """Ревью #797 (блокирующее 3): раннер погиб после публикации starting, до записи
    request.json (окно старого порядка записи): восстановление берёт квитанцию из status.json
    — восстановленный result.json её не теряет, фактических запусков ноль — attempts пуст."""
    jobs = hw_run.jobs_root()
    job = jobs / "job-20260101T000000-deadwin"
    job.mkdir(mode=0o700, parents=True)
    selection = {"source": "auto", "task_type": "code",
                 "candidate": {"agent": "a1", "model": "m1", "effort": "high"},
                 "launched": {"agent": "a1", "model": "m1", "effort": "high"},
                 "why": "мало данных", "below_threshold": False, "diverged_because": None}
    dead = subprocess.Popen(["true"])
    dead.wait()
    hw_run.write_json(job / "status.json", {
        "state": "starting", "reason": None, "rc": None, "started_at": time.time(),
        "runner_pid": dead.pid, "runner_start": hw_run.start_ticks(dead.pid),
        "agent": "a1", "task_mode": "implementation", "selection": selection})
    status = hw_run.job_status(job)
    assert status["state"] == "lost" and status["reason"] == "runner_gone"
    restored = read(job, "result.json")["selection"]
    assert restored["attempts"] == [] and "final" not in restored
    assert {key: value for key, value in restored.items() if key != "attempts"} == selection


def test_runner_death_after_retry_request_leaves_no_phantom_attempt(auto_env, tmp_path,
                                                                     calls_path, monkeypatch):
    """Ревью #797 (блокирующее 4): раннер погиб после обновления request.json для повтора, до
    запуска его процесса: восстановленный result.json не содержит несостоявшийся повтор —
    попытки только фактически стартовавшие (попытка 1 на low)."""
    repo = git_repo(tmp_path)
    fake_pi_py(auto_env, tmp_path / "auto-turns", calls_path, [("", REFUSAL), COMMIT_TURN])
    dead = subprocess.Popen(["true"])
    dead.wait()
    state = {"requests": 0}
    real_write = hw_run.write_json

    def spy(path, data):
        real_write(path, data)
        if path.name == "request.json":
            state["requests"] += 1
            if state["requests"] == 2:
                # раннер «погиб» сразу после обновления request.json для повтора:
                # его runner_pid в running-статусе — мёртвый, запуск не состоялся
                status = hw_run.read_json(path.parent / "status.json")
                real_write(path.parent / "status.json",
                           {**status, "runner_pid": dead.pid, "runner_start": None})
                raise KeyboardInterrupt

    monkeypatch.setattr(hw_run, "write_json", spy)
    with pytest.raises(KeyboardInterrupt):
        hw_run.run_task(hw_run.AUTO_AGENT_ID, "fix the bug", task_mode="implementation",
                        workdir=repo, effort="low", timeout_s=30, start_timeout_s=10)
    job = next(hw_run.jobs_root().glob("job-*"))
    status = hw_run.job_status(job)  # восстановление: running с мёртвым раннером → lost
    assert status["state"] == "lost"
    selection = read(job, "result.json")["selection"]
    assert [a["effort"] for a in selection["attempts"]] == ["low"]
    assert selection.get("final") == {"agent": "a1", "model": "m1", "effort": "low"}
    assert selection["launched"] == {"agent": "a1", "model": "m1", "effort": "low"}
    assert status["selection"] == selection


@pytest.mark.parametrize("state", ["starting", "running"])
def test_lost_disk_and_list_include_all_launches(auto_env, state):
    job = hw_run.jobs_root() / "job-20260101T000000-recovery"
    job.mkdir(mode=0o700, parents=True)
    low = {"agent": "a1", "model": "m1", "effort": "low"}
    high = {**low, "effort": "high"}
    selection = {"source": "auto", "task_type": "code", "launched": low}
    runner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    runner.terminate()
    runner.wait(timeout=10)
    hw_run.write_json(job / "request.json", {"selection": selection})
    hw_run.write_json(job / "status.json", {"state": state, "runner_pid": runner.pid,
                                           "pid": runner.pid, "selection": selection})
    hw_run.write_json(job / "launches.json", [{**low, "reason": None},
                                               {**high, "reason": "premature_finish"}])
    hw_run.job_status(job)
    disk = read(job, "status.json")
    assert disk["state"] == "lost"
    assert [a["effort"] for a in disk["selection"]["attempts"]] == ["low", "high"]
    assert disk["selection"]["final"] == high
    assert read(job, "result.json")["selection"] == disk["selection"]
    assert next(row for row in hw_run.list_jobs() if row["job_id"] == job.name)["selection"] == disk["selection"]


def test_retry_preparation_failure_selection_on_disk(auto_env, tmp_path, calls_path, monkeypatch):
    repo = git_repo(tmp_path)
    fake_pi_py(auto_env, tmp_path / "auto-turns", calls_path, [("", REFUSAL), COMMIT_TURN])
    original = hw_run.write_json
    requests = 0

    def fail_retry(path, data):
        nonlocal requests
        if path.name == "request.json":
            requests += 1
        if path.name == "command.json" and requests == 2:
            raise OSError("preparation failed")
        return original(path, data)

    monkeypatch.setattr(hw_run, "write_json", fail_retry)
    result = hw_run.run_task(hw_run.AUTO_AGENT_ID, "fix the bug", task_mode="implementation",
                             workdir=repo, effort="low", timeout_s=30, start_timeout_s=10)
    assert result["reason"] == "launch_error"
    job = Path(result["job_dir"])
    selection = read(job, "result.json")["selection"]
    assert [a["effort"] for a in selection["attempts"]] == ["low"]
    assert selection["final"]["effort"] == "low"
    assert read(job, "status.json")["selection"] == selection
    assert next(row for row in hw_run.list_jobs() if row["job_id"] == job.name)["selection"] == selection


@pytest.mark.parametrize("abandoned", [False, True])
def test_launch_failure_without_request_has_matching_selection(auto_env, abandoned):
    hw_run.jobs_root().mkdir(mode=0o700, parents=True)
    job = hw_run.jobs_root() / "job-20260101T000000-no-request"
    job.mkdir(mode=0o700, parents=True)
    selection = {"source": "auto", "task_type": "code", "launched": {"agent": "a1", "model": "m1", "effort": "low"}}
    args = dict(job_id=job.name, agent_id="a1", effort="low", started=time.time(),
                task_id=None, owner=None, selection=selection)
    if abandoned:
        hw_run._abandoned_new_job(job, OSError(), new_job=True, school="ecc", **args)
    else:
        hw_run._launch_failed(job, exc=OSError(), **args)
    assert not (job / "request.json").exists()
    result_selection = read(job, "result.json")["selection"]
    assert result_selection == {**selection, "attempts": []}
    assert read(job, "status.json")["selection"] == result_selection


def test_request_write_failure_selection_on_disk(auto_env, tmp_path, calls_path, monkeypatch):
    original = hw_run.write_json

    def fail_request(path, data):
        if path.name == "request.json":
            raise OSError("request write failed")
        return original(path, data)

    monkeypatch.setattr(hw_run, "write_json", fail_request)
    result = _run_auto(auto_env, tmp_path, calls_path)
    assert result["reason"] == "launch_error"
    job = Path(result["job_dir"])
    assert not (job / "request.json").exists()
    selection = read(job, "result.json")["selection"]
    assert selection["source"] == "auto" and selection["attempts"] == []
    assert read(job, "status.json")["selection"] == selection
    assert next(row for row in hw_run.list_jobs() if row["job_id"] == job.name)["selection"] == selection


def test_auto_requires_explicit_effort_when_only_max_ultra(auto_env, tmp_path, calls_path, capsys):
    roster = ROSTER.replace("efforts: {low: low, high: high}", "efforts: {max: max, ultra: ultra}")
    (tmp_path / "roster-auto.yaml").write_text(roster, encoding="utf-8")
    _registry(tmp_path / "models-auto.yaml", roster)
    with pytest.raises(hw_run.HwRunError, match="--effort"):
        _run_auto(auto_env, tmp_path, calls_path)
    assert not hw_run.jobs_root().exists()
    rc = hw_run.main(["task", "--agent", "auto", "--task-mode", "implementation", "fix the bug"])
    assert rc == 2 and "--effort" in capsys.readouterr().out
    assert not hw_run.jobs_root().exists()
    (tmp_path / "explicit").mkdir()
    result = _run_auto(auto_env, tmp_path / "explicit", calls_path, effort="max")
    assert result["status"] == "ok" and result["effort"] == "max"


# --- ревью #797, заметки: модель без уровней и status.json при board_claim_conflict -------------------


def _roster_without_levels(tmp_path) -> None:
    """Голова лестницы (m1 у a1) — модель без таблицы уровней: пустая запись, уровней нет вовсе
    (не то же, что «только max/ultra»)."""
    roster = ROSTER.replace("        m1:\n          efforts: {low: low, high: high}", "        m1: {}")
    assert roster != ROSTER
    (tmp_path / "roster-auto.yaml").write_text(roster, encoding="utf-8")
    _registry(tmp_path / "models-auto.yaml", roster)


def test_auto_launches_model_without_levels_without_effort(auto_env, tmp_path, calls_path, capsys):
    """Заметка 1: модель без уровней авто запускает без уровня, как явный --agent с ней — без
    требования явного --effort; в request.json уровень пуст, квитанция называет ту же связку
    без расхождения. До правки авто отказывал «нужен явный --effort», хотя явный запуск
    этой модели без уровня проходил."""
    _roster_without_levels(tmp_path)
    (agent, model, effort), _why = hw_scores.suggest_choice("code")
    assert (agent, model, effort) == ("a1", "m1", None)  # подсказка уровня не выбрала: его нет
    result = _run_auto(auto_env, tmp_path, calls_path)
    assert result["status"] == "ok", result.get("reason")
    assert result["agent"] == "a1" and result["model_key"] == "m1"
    assert result["effort"] is None and result["effort_source"] is None
    assert _read_calls(calls_path) == [{"n": 1, "model": "m1", "thinking": None}]  # без --thinking
    job = Path(result["job_dir"])
    request = read(job, "request.json")
    assert request["effort"] is None and request["requested_effort"] is None
    launched = {"agent": "a1", "model": "m1", "effort": None}
    selection = request["selection"]
    assert selection["source"] == "auto" and selection["task_type"] == "code"
    assert selection["candidate"] == launched and selection["launched"] == launched
    assert selection["diverged_because"] is None
    assert read(job, "result.json")["selection"] == {
        **selection, "attempts": [{**launched, "reason": None}], "final": launched}
    assert read(job, "status.json")["selection"]["launched"] == launched
    assert "выбор: auto → a1/m1/-" in capsys.readouterr().err


def test_auto_explicit_effort_on_model_without_levels_refuses(auto_env, tmp_path, calls_path):
    """Заметка 1: явный --effort при модели без уровней — прежний честный отказ явного запуска
    (модель уровней не принимает, автозамены нет): rc 2, ни папки задания, ни запуска."""
    _roster_without_levels(tmp_path)
    with pytest.raises(hw_run.HwRunError, match="accepts no effort levels"):
        _run_auto(auto_env, tmp_path, calls_path, effort="high")
    assert not hw_run.jobs_root().exists()
    assert not calls_path.exists()


def test_board_claim_conflict_status_keeps_selection(auto_env, tmp_path, calls_path, monkeypatch):
    """Заметка 3: путь board_claim_conflict писал status.json напрямую, без квитанции выбора —
    result.json её имел, status.json нет. Теперь одна запись на все состояния: у отказа по
    чужой живой заявке hw-board status.json несёт ту же selection, что и result.json."""
    from test_hw_run_claim_gate import _board

    monkeypatch.setenv("HW_BOARD_DB", str(_board(
        tmp_path, [("claude:other", "claude:other", ["shopware:kits"])], [("shopware:kits", "claude:other")])))
    repo = git_repo(tmp_path)
    fake_pi_py(auto_env, tmp_path / "claim-turns", calls_path, [COMMIT_TURN])
    result = hw_run.run_task(hw_run.AUTO_AGENT_ID, "fix shopware:kits", task_mode="implementation",
                             workdir=repo, owner="claude:me", timeout_s=30, start_timeout_s=10)
    assert result["status"] == "failed" and result["reason"] == "board_claim_conflict"
    assert not calls_path.exists()  # процесс не стартовал
    job = Path(result["job_dir"])
    status = read(job, "status.json")
    assert status["state"] == "failed" and status["reason"] == "board_claim_conflict"
    assert status["selection"] == read(job, "result.json")["selection"]
    assert status["selection"]["source"] == "auto"
    assert status["selection"]["launched"] == {"agent": "a1", "model": "m1", "effort": "high"}
    assert status["selection"]["attempts"] == []  # запусков ноль — launched лишь плановая связка


def test_model_missing_from_registry_counts_as_having_levels(monkeypatch):
    """Неизвестная реестру модель — не «без уровней»: авто без --effort честно отказывает."""
    class Reg:
        RegistryError = RuntimeError
        def family_block(self, _):
            return {"models": {"known": {"efforts": {}}}}
    monkeypatch.setattr(hw_run, "model_registry", lambda: Reg())
    monkeypatch.setattr(hw_run, "roster_entry", lambda _a: {"hw_run": {}})
    assert hw_run._model_has_levels("x", "known") is False
    assert hw_run._model_has_levels("x", "unknown") is True
