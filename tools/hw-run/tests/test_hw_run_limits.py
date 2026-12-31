import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import shlex
import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run
import hw_scores
from test_hw_run import OC_TEXT, _pi_says, export_json, fake, fake_opencode2, plain_env, read  # noqa: F401
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def glm_env(plain_env, monkeypatch):
    """Реальный roster/models поверх fake-cli окружения plain_env."""
    monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(ROOT / "models.yaml"))
    return plain_env


ERROR = ("ActionRequiredError: You've hit your usage limit You've saved $148 on API model usage "
         "this month with Pro. Switch to a different model or set a Spend Limit to continue with "
         "Sonnet. Your usage limits will reset when your monthly cycle ends on 11/25/2026.")


def test_monthly_limit_detection_requires_valid_future_date_and_empty_response():
    today = dt.date(2026, 11, 6)
    assert hw_run.monthly_limit_date(1, "", ERROR, today) == dt.date(2026, 11, 25)
    assert hw_run.monthly_limit_date(0, "", ERROR, today) is None
    assert hw_run.monthly_limit_date(1, ERROR, "", today) is None
    assert hw_run.monthly_limit_date(1, "", "429 usage limit", today) is None
    assert hw_run.monthly_limit_date(1, "", ERROR.replace("11/25/2026", "11/05/2026"), today) is None
    assert hw_run.monthly_limit_date(1, "", ERROR.replace("11/25/2026", "12/17/2026"), today) is None


@pytest.fixture
def fleet(plain_env, tmp_path, monkeypatch):
    """Real roster/registry, fake executors only; all writes stay in tmp_path."""
    roster = yaml.safe_load(Path(hw_run.DEFAULT_ROSTER).read_text())
    # Fakes cover cursor-agent and pi only, so the agy step is dropped from the code fallback;
    # the real order is pinned in test_family_names.test_scoring_ladders_and_fallbacks_follow_the_method.
    roster["scoring"]["fallback"]["code"].remove("hydrogen-agy")
    path = tmp_path / "roster.yaml"
    path.write_text(yaml.safe_dump(roster))
    monkeypatch.setenv("HW_RUN_ROSTER", str(path))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(hw_run.REPO_ROOT / "models.yaml"))
    config = tmp_path / "executor.json"
    calls = tmp_path / "calls.json"
    config.write_text(json.dumps({"error": ERROR, "failures": 1}))
    # Every successful model proves itself using the normal runtime verifier.
    expanded = hw_run.model_registry().expand_roster(roster)
    catalog = {}
    for entry in expanded["models"]:
        block = entry.get("hw_run") or {}
        if block.get("cli") == "cursor-agent":
            for key, spec in block["models"].items():
                for token in [spec.get("id", key), *(spec.get("efforts") or {}).values()]:
                    catalog[token] = token
    script = f'''#!{sys.executable}
import json, subprocess, sys
from pathlib import Path
config = json.loads(Path({str(config)!r}).read_text())
calls = Path({str(calls)!r})
catalog = {catalog!r}
if '--list-models' in sys.argv:
    print('\\n'.join(k + ' - ' + v for k, v in catalog.items()))
    sys.exit(0)
model = sys.argv[sys.argv.index('--model') + 1]
history = json.loads(calls.read_text()) if calls.exists() else []
history.append(model)
calls.write_text(json.dumps(history))
config.update((config.get('by_call') or {{}}).get(str(len(history))) or {{}})  # сценарий запуска N поверх общего
if len(history) <= config.get('failures', 0):
    if config.get('change'):
        Path('changed.txt').write_text('changed')
    if config.get('edit_path'):
        Path(config['edit_path']).write_text('changed again')
    if config.get('commit'):
        subprocess.run(['git', 'add', '.'], check=True)
        subprocess.run(['git', 'commit', '-qm', 'fake executor commit'], check=True)
    for event in config.get('events', []):
        print(json.dumps(event, ensure_ascii=False))
    if config.get('pad'):
        sys.stdout.write('x' * config['pad'])  # одна гигантская строка без переноса: быстрый парс
    if config.get('stdout_error'):
        print(json.dumps({{'type': 'result', 'subtype': 'error', 'is_error': True, 'error': config['error']}}))
    else:
        print(config['error'], file=sys.stdout if config.get('raw_stdout') else sys.stderr)
    sys.exit(1)
answer = config.get('answer', 'Готово.')
if config.get('edit_path'):  # успешный запуск тоже может оставить правку: частичная работа
    Path(config['edit_path']).write_text('changed again')
if Path(sys.argv[0]).name == 'pi':
    thinking = sys.argv[sys.argv.index('--thinking') + 1] if '--thinking' in sys.argv else None
    print(json.dumps({{'type': 'message_end', 'message': {{'role': 'assistant', 'model': model,
          'thinkingLevel': thinking, 'content': [{{'type': 'text', 'text': answer}}]}}}}))
    print(json.dumps({{'type': 'agent_end'}}))
else:
    print(json.dumps({{'type': 'system', 'subtype': 'init', 'model': model}}))
    print(json.dumps({{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': answer}}))
'''
    for name in ("cursor-agent", "pi"):
        target = plain_env / name
        target.write_text(script)
        target.chmod(0o755)
    return path, config, calls


def configure(fleet, **values):
    config = fleet[1]
    config.write_text(json.dumps({**json.loads(config.read_text()), **values}))


def change_roster(fleet, change):
    path = fleet[0]
    data = yaml.safe_load(path.read_text())
    change(data)
    path.write_text(yaml.safe_dump(data))


def run(fleet, tmp_path, **kwargs):
    kwargs.setdefault("workdir", tmp_path)
    return hw_run.run_task("sonnet-cursor", "do the task", task_mode="implementation",
                           timeout_s=15, start_timeout_s=5, **kwargs)


def limits():
    import hw_limits
    return hw_limits


@pytest.fixture
def clock(monkeypatch):
    module = limits()
    monkeypatch.setattr(module, "now", lambda: dt.datetime(2026, 11, 6, tzinfo=dt.timezone.utc))
    return module


def block(clock):
    assert clock.remember("cursor-premium", dt.date(2026, 11, 25), "job-source")


def block_sonnet_carriers(clock):
    """Модель семейства sonnet с 30.11.2026 едёт и через программу claude (sonnet-claude; ключ
    квоты там — сама модель, без пула): закрыты обе квоты, иначе подсказка законно берёт
    открытого носителя."""
    block(clock)
    assert clock.remember(hw_run.resolve_plan("sonnet-claude")["quota_key"], dt.date(2026, 11, 25), "job-source")


def test_task_recognizes_real_monthly_refusal(fleet, tmp_path, clock):
    result = run(fleet, tmp_path)
    assert result["reason"] == "limit"
    assert not any(r["available"] for r in hw_run.available_models("opus-cursor"))


@pytest.mark.parametrize("stdout_error", [False, True])
def test_real_error_blocks_pool_but_not_remaining_cursor(fleet, tmp_path, clock, stdout_error):
    configure(fleet, stdout_error=stdout_error)
    result = run(fleet, tmp_path)  # non-git: record limit without retry
    assert result["reason"] == "limit"
    records = clock.active()
    assert records["cursor-premium"]["reset_date"] == "2026-11-25"
    assert records["cursor-premium"]["job_id"] == result["job_id"]
    assert clock.path().stat().st_mode & 0o777 == 0o600
    for agent in ("opus-cursor", "sonnet-cursor", "haiku-cursor"):
        rows = hw_run.available_models(agent)
        assert rows and all(not r["available"] for r in rows)
        assert all(r["status"] == "недоступна: лимит cursor-premium до 25.11.2026" for r in rows)
    for agent in ("composer-cursor", "auto-cursor", "grok-cursor"):
        assert any(r["available"] for r in hw_run.available_models(agent))


@pytest.mark.parametrize("error", ["429 usage limit", ERROR.replace("11/25/2026", "11/05/2026"),
                                      ERROR.replace("11/25/2026", "12/17/2026"),
                                      ERROR.replace("11/25/2026", "99/25/2026")])
def test_invalid_or_missing_reset_never_blocks(fleet, tmp_path, clock, error):
    configure(fleet, error=error)
    run(fleet, tmp_path)
    assert clock.active() == {}
    if "reset" in error:
        events = (clock.path().parent / "events/events.jsonl").read_text()
        assert "limit_date_invalid" in events


@pytest.mark.parametrize("source", ["mcp_stderr", "tool_call", "assistant", "stdout_text", "noncursor", "wrong_provider"])
def test_only_cursor_service_monthly_error_can_block(fleet, tmp_path, clock, source):
    agent = "sonnet-cursor"
    if source == "mcp_stderr":
        configure(fleet, error="MCP example.invalid: usage limit; reset on 11/25/2026")
    elif source in ("tool_call", "assistant"):
        configure(fleet, error="", events=[{"type": source, "error": ERROR}])
    elif source == "stdout_text":
        configure(fleet, raw_stdout=True)
    elif source == "noncursor":
        agent = "terra-pi"
    else:
        def changes(data):
            next(e for e in data["models"] if e["id"] == agent)["hw_run"]["provider"] = "other"
        change_roster(fleet, changes)
    result = hw_run.run_task(agent, "task", task_mode="implementation", workdir=tmp_path)
    assert result["rc"] == 1 and result["reason"] == "exit_nonzero"
    assert "limit_reset_date" not in result
    assert clock.active() == {}


ZAI_RATE = '429: {"code":"1302","message":"您的账户已达到速率限制，请您控制请求频率"}'
ZAI_QUOTA = ('429: {"code":"1308","message":"已达到 5 小时的使用上限。'
             '您的限额将在 2026-11-23 03:59:54 重置。"}')
REFUSAL = "Задача не выполнена: реализация не изменена"


def pi_error_stream(error, noise=""):
    """Поток pi: результат инструмента с посторонним текстом, затем отказ провайдера
    (форма реального сбоя: в выводе инструментов есть слова
    «quota» и «429», отказ — предел частоты 1302)."""
    tool = {"type": "tool_execution_end", "toolName": "bash",
            "result": {"content": [{"type": "text", "text": noise}]}}
    failed = {"type": "message_end", "message": {"role": "assistant", "content": [],
                                                 "stopReason": "error", "errorMessage": error}}
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in (
        tool, failed, {"type": "agent_end"},
        {"type": "auto_retry_end", "success": False, "attempt": 3, "finalError": error}))


@pytest.mark.parametrize("error, expected", [
    (ZAI_RATE, "1302"),
    ("429 rate limit", None),
    (ZAI_QUOTA, None),
])
def test_rate_limit_code_is_recorded_only_for_provider_error(error, expected):
    result = hw_run.classify("pi", 0, pi_error_stream(error, noise=ZAI_RATE), "", None)
    assert result.get("rate_limit_code") == expected


def test_provider_rate_limit_is_not_an_exhausted_quota():
    # Добавка координатора 23.11.2026: z.ai 1302 — предел частоты запросов, квота при этом есть.
    stdout = pi_error_stream(ZAI_RATE, noise="quota 429 rate limit out of usage insufficient credits")
    result = hw_run.classify("pi", 0, stdout, "", None)
    assert result["status"] == "failed" and result["reason"] == "rate_limited"
    assert "limit_reset_date" not in result and "limit_retry_safe" not in result


@pytest.mark.parametrize("error", [
    ZAI_QUOTA,
    "429: You exceeded your current quota, please check your plan and billing details",
    "Rate limit reached for requests; insufficient credits on this account",
])
def test_exhausted_quota_stays_limit(error):
    assert hw_run.classify("pi", 0, pi_error_stream(error), "", None)["reason"] == "limit"


ZAI_QUOTA_EN = ('429: {"code":"1308","message":"Usage limit reached for 5 hour. '
                'Reset at 2026-11-23 03:59:54"}')


@pytest.mark.parametrize("error, reset_date, reset_at", [
    (ZAI_QUOTA, "2026-11-23", "2026-11-23T03:59:54+08:00"),
    (ZAI_QUOTA_EN, "2026-11-23", "2026-11-23T03:59:54+08:00"),
])
def test_zai_1308_carries_reset_date(error, reset_date, reset_at, monkeypatch):
    # 1308 — окно квоты; штамп без пояса — пекинское (UTC+8). now за ~2 ч до сброса
    # (внутри 5h15m), иначе предохранитель подменит на now+5h.
    import datetime
    monkeypatch.setattr(hw_run.hw_limits, "now",
                        lambda: datetime.datetime(2026, 11, 22, 18, 0, tzinfo=datetime.timezone.utc))
    result = hw_run.classify("pi", 0, pi_error_stream(error), "", None)
    assert result["reason"] == "limit"
    assert result.get("limit_reset_date") == reset_date
    assert result.get("limit_reset_at") == reset_at
    rate = hw_run.classify("pi", 0, pi_error_stream(ZAI_RATE), "", None)
    assert rate["reason"] == "rate_limited" and "limit_reset_date" not in rate


def test_zai_1308_block_ends_at_beijing_instant(tmp_path, monkeypatch):
    """reset at 2026-11-23 03:59:54 (UTC+8) — блок до 2026-11-22 19:59:54Z, не до 24.11 12:00Z."""
    import datetime as dt
    import hw_limits
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    reset = dt.datetime(2026, 11, 23, 3, 59, 54, tzinfo=hw_run.ZAI_RESET_ZONE)
    assert hw_limits.remember("zai-pool", reset, "job-zai-1308")
    before = dt.datetime(2026, 11, 22, 19, 59, 0, tzinfo=dt.timezone.utc)
    after = dt.datetime(2026, 11, 22, 20, 0, 0, tzinfo=dt.timezone.utc)
    noon_next = dt.datetime(2026, 11, 24, 12, 0, 0, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(hw_limits, "now", lambda: before)
    assert "zai-pool" in hw_limits.active()
    monkeypatch.setattr(hw_limits, "now", lambda: after)
    assert "zai-pool" not in hw_limits.active()
    monkeypatch.setattr(hw_limits, "now", lambda: noon_next)
    assert "zai-pool" not in hw_limits.active()


def test_zai_1308_guard_clamps_past_and_far_future(monkeypatch):
    """Предохранитель: сброс в прошлом или дальше 5h15m → now + 5h (оба края)."""
    import datetime as dt
    now = dt.datetime(2026, 11, 23, 23, 17, tzinfo=dt.timezone.utc)  # как job …cff7c3
    past = hw_run.quota_reset_at("reset at 2026-11-23 10:00:00", now)
    assert past == now + hw_run.ZAI_WINDOW
    far = hw_run.quota_reset_at("reset at 2026-11-24 20:00:00", now)  # +12h45m как UTC
    assert far == now + hw_run.ZAI_WINDOW
    # Живой случай: UTC+8 → 02:30 UTC, через 3h13m — в пределах окна.
    ok = hw_run.quota_reset_at("reset at 2026-11-24 10:30:50", now)
    assert ok == dt.datetime(2026, 11, 24, 10, 30, 50, tzinfo=hw_run.ZAI_RESET_ZONE)


def test_zai_1308_guard_catches_a_reset_on_an_earlier_date(monkeypatch):
    """Сброс в прошлом на вчерашней (пекинской) дате — не None, а now + 5h: предохранитель
    срабатывает и для прошлого (Codex, круг 4: reset at 2026-11-23 23:59:59 при now 00:01Z)."""
    import datetime as dt
    now = dt.datetime(2026, 11, 24, 0, 1, tzinfo=dt.timezone.utc)
    assert hw_run.quota_reset_at("reset at 2026-11-23 23:59:59", now) == now + hw_run.ZAI_WINDOW
    assert hw_run.quota_reset_at("限额将在 2026-10-01", now) == now + hw_run.ZAI_WINDOW  # давняя дата — тот же предохранитель
    monkeypatch.setattr(hw_run.hw_limits, "now", lambda: now)
    result = hw_run.classify("pi", 0, pi_error_stream(ZAI_QUOTA_EN.replace("03:59:54", "23:59:59")), "", None)
    assert result["reason"] == "limit" and result["limit_reset_at"] == (now + hw_run.ZAI_WINDOW).isoformat()


@pytest.mark.parametrize("text", ["429 rate limit", "429 Too Many Requests", "rate_limit_error",
                                  "HTTP 429: Request throttled, retry later", ZAI_RATE])
def test_generic_rate_limit_words_are_rate_limited_and_not_a_cursor_window(text):
    result = hw_run.classify("pi", 1, "", text, None)
    assert result["reason"] == "rate_limited" and "limit_reset_date" not in result


@pytest.mark.parametrize("text", ["Too Many Requests", "Request throttled, retry later"])
def test_words_that_never_were_a_limit_stay_what_they_were(text):
    # Вычитание не расширяет класс: без 429 и «rate limit» прежнее правило лимитом это не называло.
    assert hw_run.classify("pi", 1, "", text, None)["reason"] == "exit_nonzero"


def test_rate_words_of_tool_output_decide_nothing():
    quota = hw_run.classify("pi", 0, pi_error_stream(ZAI_QUOTA, noise="rate limit too many requests"), "", None)
    assert quota["reason"] == "limit"  # отказ провайдера — квота, слова инструментов не считаются
    # Правка вычитанием: rate_limited — подмножество прежнего класса limit; чего лимитом не
    # называли (в потоке только слова инструментов), то и не называется.
    noise = "too many requests, throttled, 速率限制"
    other = hw_run.classify("pi", 1, pi_error_stream("ECONNRESET", noise=noise), "", None)
    assert other["reason"] == "stop_error"


def test_glm_1302_retries_with_backoff_without_marking_quota(fleet, tmp_path, clock, monkeypatch):
    delays = []
    monkeypatch.setattr(hw_run, "_rate_limit_sleep", delays.append, raising=False)
    configure(fleet, error="", failures=3, events=[
        {"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error",
                                            "errorMessage": ZAI_RATE}},
        {"type": "agent_end"},
    ])
    result = hw_run.run_task("glm-pi", "task", task_mode="implementation", workdir=tmp_path,
                             timeout_s=240)
    assert result["status"] == "ok"
    assert delays == [30, 60, 120]
    assert clock.active() == {}
    assert len(json.loads(fleet[2].read_text())) == 4


def test_claim_appearing_during_1302_wait_prevents_new_process(fleet, tmp_path, monkeypatch):
    from test_hw_run_claim_gate import _board

    board = _board(tmp_path, [("claude:other", "claude:other", [])])
    monkeypatch.setenv("HW_BOARD_DB", str(board))
    def claim_during_wait(_seconds):
        import sqlite3
        with sqlite3.connect(board) as conn:
            conn.execute("INSERT INTO claims VALUES (?, ?)", ("shopware:kits", "claude:other"))
    monkeypatch.setattr(hw_run, "_rate_limit_sleep", claim_during_wait)
    configure(fleet, error="", failures=1, events=_1302_events())
    result = hw_run.run_task("glm-pi", "shopware:kits", task_mode="implementation", workdir=tmp_path,
                             owner="claude:me", timeout_s=240)
    assert len(json.loads(fleet[2].read_text())) == 1
    receipt = json.loads((Path(result["job_dir"]) / "result.json").read_text())
    assert "shopware:kits" in json.dumps(receipt, ensure_ascii=False)
    assert receipt["status"] == "failed" and receipt["reason"] == "board_claim_conflict"
    assert receipt["attempts"][0]["reason"] == "rate_limited"
    status = json.loads((Path(result["job_dir"]) / "status.json").read_text())
    assert status["state"] == "failed" and status["reason"] == "board_claim_conflict"


def test_claim_refusal_reports_owner_after_handoff(fleet, tmp_path, monkeypatch):
    from test_hw_run_claim_gate import _board
    board = _board(tmp_path, [("claude:other", "claude:other", [])])
    monkeypatch.setenv("HW_BOARD_DB", str(board))
    def move_and_claim(_seconds):
        import sqlite3
        with sqlite3.connect(board) as conn:
            conn.execute("INSERT INTO claims VALUES (?, ?)", ("shopware:kits", "claude:other"))
        job = next(p for p in hw_run.jobs_root().glob("job-*") if p.is_dir())
        (job / "owner.json").write_text(json.dumps({"owner": "claude:b"}))
    monkeypatch.setattr(hw_run, "_rate_limit_sleep", move_and_claim)
    configure(fleet, error="", failures=1, events=_1302_events())
    result = hw_run.run_task("glm-pi", "shopware:kits", task_mode="implementation", workdir=tmp_path,
                             owner="claude:a", timeout_s=240)
    receipt = json.loads((Path(result["job_dir"]) / "result.json").read_text())
    assert result["owner"] == receipt["owner"] == "claude:b"


def test_glm_1302_records_every_failed_attempt(fleet, tmp_path, monkeypatch):
    delays = []
    monkeypatch.setattr(hw_run, "_rate_limit_sleep", delays.append)
    configure(fleet, error="", failures=4, events=[
        {"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error",
                                            "errorMessage": ZAI_RATE}},
        {"type": "agent_end"},
    ])
    result = hw_run.run_task("glm-pi", "task", task_mode="implementation", workdir=tmp_path,
                             timeout_s=240)
    assert result["reason"] == "rate_limited"
    assert delays == [30, 60, 120]
    assert [attempt["n"] for attempt in result["attempts"]] == [1, 2, 3, 4]
    assert len(json.loads(fleet[2].read_text())) == 4


def test_glm_1302_does_not_sleep_past_task_deadline(fleet, tmp_path, monkeypatch):
    delays = []
    monkeypatch.setattr(hw_run, "_rate_limit_sleep", delays.append)
    configure(fleet, error="", events=[
        {"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error",
                                            "errorMessage": ZAI_RATE}},
        {"type": "agent_end"},
    ])
    result = hw_run.run_task("glm-pi", "task", task_mode="implementation", workdir=tmp_path,
                             timeout_s=10)
    assert result["reason"] == "rate_limited"
    assert delays == []
    assert len(json.loads(fleet[2].read_text())) == 1


@pytest.mark.parametrize("answer, cancel, alive", [("false", True, True), ("true", True, False), ("false", False, False)])
def test_failed_stop_before_a_deferred_retry_reaches_the_status(glm_env, tmp_path, monkeypatch, answer, cancel, alive):
    """#527: 1302, остановка сессии не подтверждена, отмена между попытками — признак не теряется."""
    fake(glm_env, "opencode2", """
        if [ "$1" = api ]; then echo '{"interrupted":__ANSWER__}'; exit 0; fi
        echo '{"type":"step_start","sessionID":"ses_al1ve"}'
        echo '__ERROR__' >&2
        exit 1
    """.replace("__ANSWER__", answer).replace("__ERROR__", ZAI_RATE))

    def between(*args, **kwargs):
        if cancel:
            hw_run.cancel_job(next(Path(os.environ["HW_RUN_JOBS"]).glob("job-*")))
        raise hw_run.HwRunError("замены нет")
    monkeypatch.setattr(hw_run, "_rate_limit_1302_replacement_plan", between)
    result = hw_run.run_task("glm-oc", "task", task_mode="implementation", workdir=tmp_path, timeout_s=240)
    status = json.loads((Path(result["job_dir"]) / "status.json").read_text())
    assert (status["state"] == "cancelled") is cancel and "stop_unconfirmed" not in result
    assert status.get("survivors_unverified", False) is alive


@pytest.mark.parametrize("answers, alive", [(["true", "false"], True), (["false", "true"], True), (["true", "true"], False)])
def test_cancel_in_a_retry_pause_remembers_every_failed_stop(glm_env, tmp_path, monkeypatch, answers, alive):
    """#527: 1302 дважды, отмена в паузе перед третьим запуском — помнится остановка любой попытки."""
    seen = tmp_path / "seen"
    fake(glm_env, "opencode2", """
        if [ "$1" = api ]; then
            echo x >> __SEEN__; [ $(wc -l < __SEEN__) = 1 ] && a=__A__ || a=__B__
            echo "{\\"interrupted\\":$a}"; exit 0
        fi
        echo '{"type":"step_start","sessionID":"ses_al1ve"}'
        echo '__ERROR__' >&2
        exit 1
    """.replace("__SEEN__", str(seen)).replace("__A__", answers[0]).replace("__B__", answers[1]).replace("__ERROR__", ZAI_RATE))

    def pause(_seconds):
        if seen.exists() and len(seen.read_text().split()) == 2:
            hw_run.cancel_job(next(Path(os.environ["HW_RUN_JOBS"]).glob("job-*")))
    monkeypatch.setattr(hw_run, "_rate_limit_sleep", pause)
    result = hw_run.run_task("glm-oc", "task", task_mode="implementation", workdir=tmp_path, timeout_s=600)
    status = json.loads((Path(result["job_dir"]) / "status.json").read_text())
    assert len(seen.read_text().split()) == 2
    assert status["state"] == "cancelled" and status.get("survivors_unverified", False) is alive
    assert "stop_unconfirmed" not in result and "stop_unconfirmed" not in read(Path(result["job_dir"]), "result.json")


@pytest.fixture
def receipt_writes(monkeypatch):
    """Причины, с которыми записана итоговая квитанция result.json (write_result), по порядку:
    «ровно один раз» видно напрямую, а не по содержимому файла."""
    writes = []
    real = hw_run.write_result
    monkeypatch.setattr(hw_run, "write_result",
                        lambda job, result: writes.append(result.get("reason")) or real(job, result))
    return writes


def _1302_events():
    return [{"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error",
                                                  "errorMessage": ZAI_RATE}},
            {"type": "agent_end"}]


def test_1302_retry_premature_finish_writes_final_receipt(fleet, tmp_path, monkeypatch, receipt_writes):
    """Круг 4 #679 (review Codex): после 1302 повтор кончился пустым завершением. Квитанция
    повтора была отложена (defer_premature рассчитан на новый 1302), а цикл вернул итог
    вызывающему: задание кончилось, а result.json нет и status.json навсегда running. Любой
    выход из цикла повторов пишет итоговую квитанцию ровно один раз — с итоговой причиной."""
    monkeypatch.setattr(hw_run, "_rate_limit_sleep", lambda seconds: None)
    repo = committed_repo(tmp_path / "repo")
    configure(fleet, error="", failures=0, answer=REFUSAL, events=_1302_events(),
              by_call={"1": {"failures": 1}})  # запуск 1 — 1302, запуск 2 — отказ без правки
    result = hw_run.run_task("glm-pi", "task", task_mode="implementation", workdir=repo, timeout_s=240)
    assert result["status"] == "failed" and result["reason"] == "premature_finish"
    assert [attempt["reason"] for attempt in result["attempts"]] == ["rate_limited", "premature_finish"]
    assert len(json.loads(fleet[2].read_text())) == 2
    job = Path(result["job_dir"])
    assert hw_run.job_status(job)["state"] == "failed"  # не running навсегда
    receipt = hw_run.read_json(job / "result.json")
    assert receipt["reason"] == "premature_finish" and receipt["attempts"] == result["attempts"]
    assert hw_run.read_json(job / "attempt-1/result.json")["reason"] == "rate_limited"
    assert receipt_writes == ["premature_finish"]


def test_1302_retry_limit_retry_safe_writes_final_receipt(fleet, tmp_path, clock, monkeypatch, receipt_writes):
    """То же для квоты: повтор после 1302 кончился датированным отказом без правки
    (limit_retry_safe — признак ставит только cursor-agent). Лестница для повтора не вызывается,
    отложенная квитанция не писалась. Выход из цикла с квотой без лестницы пишет итоговую
    квитанцию с reason limit."""
    monkeypatch.setattr(hw_run, "_rate_limit_sleep", lambda seconds: None)
    repo = committed_repo(tmp_path / "repo")
    configure(fleet, error=ZAI_RATE, failures=2, by_call={"2": {"error": ERROR}})  # 1 — 1302, 2 — месячный лимит
    result = hw_run.run_task("sonnet-cursor", "task", task_mode="implementation", workdir=repo,
                             timeout_s=240)
    assert result["status"] == "failed" and result["reason"] == "limit" and result["limit_retry_safe"] is True
    assert "substituted_from" not in result  # лестница не вызывалась: повтор той же связкой
    assert len(json.loads(fleet[2].read_text())) == 2
    job = Path(result["job_dir"])
    assert hw_run.job_status(job)["state"] == "failed"
    receipt = hw_run.read_json(job / "result.json")
    assert receipt["reason"] == "limit" and receipt["limit_retry_safe"] is True
    assert receipt_writes == ["limit"]


def test_1302_retry_partial_keeps_the_receipt_of_the_attempt(fleet, tmp_path, monkeypatch, receipt_writes):
    """Повтор после 1302 отработал с частичной работой (partial): пару статус+квитанция написал
    сам повтор, и итоговая запись цикла повторов её не переписывает — status partial не
    превращается в failed, квитанция записана один раз."""
    monkeypatch.setattr(hw_run, "_rate_limit_sleep", lambda seconds: None)
    repo = committed_repo(tmp_path / "repo")
    configure(fleet, error="", failures=0, events=_1302_events(),
              answer="Задание выполнено частично: сделана только половина.",
              by_call={"1": {"failures": 1}, "2": {"edit_path": "work.txt"}})
    result = hw_run.run_task("glm-pi", "task", task_mode="implementation", workdir=repo, timeout_s=240)
    assert result["status"] == "partial" and result["reason"] == "self_reported_partial"
    job = Path(result["job_dir"])
    assert hw_run.job_status(job)["state"] == "partial"
    assert hw_run.read_json(job / "result.json")["status"] == "partial"
    assert receipt_writes == ["self_reported_partial"]


def _staged_opencode2(bin_dir, counter, tmp_path, export_model="zai-coding-plan/glm-5.3", variant="high",
                      failures=1):
    """Запуски 1..failures отвечают 1302, остальные — успех с моделью export_model."""
    run_body = f'''
n=$(cat {counter})
echo $((n+1)) > {counter}
if [ "$n" -lt {failures} ]; then
  echo '{{"type":"error","error":{{"message":{json.dumps(ZAI_RATE)}}}}}'
  exit 1
fi
{OC_TEXT}
'''
    fake_opencode2(bin_dir, run_body, export=export_json(export_model, variant=variant))


@pytest.mark.parametrize("kwargs, expect_agent, expect_model, variant", [
    ({"task_type": "large"}, "glm-oc", "zai-coding-plan/glm-5.3", "high"),
    ({"kind": "chore", "effort": "low"}, "glm-flash-oc", "zai-coding-plan/glm-5.3-flash", "low"),
])
def test_glm_54_1302_downgrades_with_substitution(glm_env, tmp_path, kwargs, expect_agent, expect_model, variant):
    counter = tmp_path / "oc_calls"
    counter.write_text("0")
    _staged_opencode2(glm_env, counter, tmp_path, export_model=expect_model, variant=variant)
    result = hw_run.run_task("glm-oc", "task", task_mode="implementation", workdir=tmp_path,
                             timeout_s=60, start_timeout_s=5, **kwargs)
    assert result["status"] == "ok", f"result is {result}"
    assert result["substitution_reason"] == "rate_limit 1302"
    assert result["substituted_from"] == {"agent": "glm-oc", "model": "zai-coding-plan/glm-5.4"}
    assert result["agent"] == expect_agent and result["model_key"] == expect_model


def test_1302_in_review_steps_down_to_a_reviewer_capable_model(glm_env, tmp_path):
    """Решение владельца, вариант Б (30.11): 1302 в review даёт шаг вниз на модель с ролью reviewer
    (glm-5.3): flash (только worker) отклонялся проверкой роли (_check_route) — повтор терялся.
    План замены проходит проверку роли, повтор отвечает; в implementation шаг вниз остаётся прежним
    (не-large — flash, test_glm_54_1302_downgrades_with_substitution)."""
    counter = tmp_path / "oc_calls"
    counter.write_text("0")
    _staged_opencode2(glm_env, counter, tmp_path, export_model="zai-coding-plan/glm-5.3", variant="high",
                      failures=1)
    result = hw_run.run_task("glm-oc", "task", task_mode="review", workdir=tmp_path,
                             timeout_s=120, start_timeout_s=5)
    assert result["status"] == "ok", f"result is {result}"
    assert result["substitution_reason"] == "rate_limit 1302"
    assert result["substituted_from"] == {"agent": "glm-oc", "model": "zai-coding-plan/glm-5.4"}
    assert result["agent"] == "glm-oc" and result["model_key"] == "zai-coding-plan/glm-5.3"


@pytest.mark.parametrize("agent, model, review_plan, implementation_plan", [
    ("glm-oc", "zai-coding-plan/glm-5.4", ("glm-oc", "zai-coding-plan/glm-5.3"),
     ("glm-flash-oc", "zai-coding-plan/glm-5.3-flash")),
    ("glm-pi", "glm-5.4", ("glm-pi", "glm-5.3"), ("glm-flash-pi", "glm-5.3-flash")),
])
def test_1302_replacement_plan_in_review_passes_the_role_check(glm_env, agent, model, review_plan,
                                                                implementation_plan):
    """План замены после 1302 в review — модель с ролью reviewer (glm-5.3) и проходит _check_route;
    в implementation — flash, как прежде (у правки жёсткой роли нет, круг 3). На prev-rev review-план
    выбирал flash и проверкой роли отклонялся."""
    result = {"agent": agent, "model_key": model, "mode": "review", "effort": "low"}
    plan = hw_run._rate_limit_1302_replacement_plan(result)
    assert (plan["agent"], plan["resolved_model_id"]) == review_plan
    hw_run._check_route(plan, "review", "review")  # не отказывает
    impl = hw_run._rate_limit_1302_replacement_plan({**result, "mode": "implementation"})
    assert (impl["agent"], impl["resolved_model_id"]) == implementation_plan


def test_1302_substitute_rejects_agent_with_auth_failure(glm_env, monkeypatch):
    now = 1_000_000.0
    failure = {"kind": "run", "agent": "glm-flash-oc", "status": "failed", "reason": "auth", "ts": now - 60}
    result = {"agent": "glm-oc", "model_key": "zai-coding-plan/glm-5.4", "mode": "implementation", "effort": "low"}
    with pytest.raises(hw_run.HwRunError, match="auth"):
        hw_run._rate_limit_1302_replacement_plan(result, records=[failure], now=now)
    plan = hw_run._rate_limit_1302_replacement_plan(result, records=[], now=now)
    assert plan["agent"] == "glm-flash-oc"


def test_every_cancelled_status_remembers_a_failed_stop(tmp_path):
    """#527: признак ставит сама запись статуса — и при отмене в очереди за слотом, и в любом другом месте."""
    attempt = tmp_path / "attempt-1"
    attempt.mkdir()
    (attempt / "result.json").write_text('{"stop_unconfirmed": false}')
    for state, alive in (("cancelled", True), ("failed", False), ("running", False)):
        hw_run._write_job_status(tmp_path, {"state": state})
        assert read(tmp_path, "status.json").get("survivors_unverified", False) is alive


def test_1302_substitute_with_an_exhausted_month_is_refused(glm_env, monkeypatch):
    """#733: замена после 1302 проходит ту же проверку месячного блока, что и обычный план."""
    result = {"agent": "glm-oc", "model_key": "zai-coding-plan/glm-5.4", "mode": "implementation", "effort": "low"}
    model = hw_run._rate_limit_1302_replacement_plan(result)["resolved_model_id"]
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda *a, **k: {
        model: {"reset_date": "2099-01-01", "job_id": "job-x", "noticed_at": "2026-01-01T00:00:00+00:00"}})
    with pytest.raises(hw_run.HwRunError, match="месячная квота"):
        hw_run._rate_limit_1302_replacement_plan(result)


def test_substitute_blocked_after_the_choice_is_not_launched(glm_env, tmp_path, monkeypatch):
    """#733: месячный блок появился между выбором замены и запуском — отказ до папки задания и процесса."""
    plan = hw_run._rate_limit_1302_replacement_plan(
        {"agent": "glm-oc", "model_key": "zai-coding-plan/glm-5.4", "mode": "implementation", "effort": "low"})
    monkeypatch.setattr(hw_run, "_monthly_quota_block_reason", lambda p, *a: "месячный блок" if p is plan else None)
    monkeypatch.setattr(hw_run, "_prepare_launch", lambda *a, **k: pytest.fail("замена готовится к запуску"))
    with pytest.raises(hw_run.HwRunError, match="замена не запущена: месячный блок"):
        hw_run._run_task_once(plan["agent"], "hi", task_mode="implementation", workdir=tmp_path, replacement_plan=plan)


def test_1302_run_never_launches_auth_failed_substitute_and_reads_fresh_per_retry(glm_env, tmp_path, monkeypatch):
    now = 1_800_000_000.0
    failure = {"kind": "run", "agent": "glm-flash-oc", "status": "failed", "reason": "auth", "ts": now - 60}
    reads = []
    monkeypatch.setattr(hw_run.time, "time", lambda: now)
    monkeypatch.setattr(hw_run.hw_scores, "read_records", lambda: reads.append(1) or [failure])
    attempts = []
    result = {"status": "failed", "reason": "rate_limited", "rate_limit_code": "1302",
              "agent": "glm-oc", "model_key": "zai-coding-plan/glm-5.4", "mode": "implementation",
              "effort": "low", "task_type": "code", "job_dir": str(tmp_path)}
    monkeypatch.setattr(hw_run, "_run_task_once", lambda *a, **kw: attempts.append(kw) or result)
    monkeypatch.setattr(hw_run, "_finish_first_attempt", lambda job, first, attempts, cancelled: first)
    monkeypatch.setattr(hw_run, "_board_event", lambda *a, **kw: None)
    refused = hw_run.run_task("glm-oc", "test")
    assert refused["reason"] == "rate_limited"
    assert len(attempts) == 1 and len(reads) == 2  # старт задания + свежее чтение перед решением о повторе
    assert "сбой входа (auth) у замены" in refused["retry_refused"]  # причина отказа от замены видна в итоге


def test_monthly_retry_re_reads_journal_and_skips_auth_failed_substitute(glm_env, tmp_path, monkeypatch):
    """Журнал для отсечения сбоя входа у автоматического повтора читается заново перед
    решением о повторе (раз на повтор), а не берётся снимком старта задания: сбой входа
    кандидата замены, дописанный в журнал между попытками, повтор отрезает — заменой
    становится следующий кандидат. Часы фиксированы, реального времени нет."""
    now = 1_800_000_000.0
    journal: list = []
    reads = []
    monkeypatch.setattr(hw_run.time, "time", lambda: now)
    monkeypatch.setattr(hw_run.hw_scores, "read_records", lambda: (reads.append(1), list(journal))[1])
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda: {})
    blocked_key = hw_run.resolve_plan("glm-oc", task_mode="implementation")["quota_key"]
    monkeypatch.setattr(hw_run.hw_limits, "reason",
                        lambda key, blocks: "тест: месячный лимит" if key == blocked_key else None)
    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    result = {"status": "failed", "reason": "limit", "limit_retry_safe": True,
              "agent": "glm-oc", "model_key": "zai-coding-plan/glm-5.4", "mode": "implementation",
              "task_type": "code", "effort": "low", "job_dir": str(tmp_path)}
    calls = []

    def fake_once(agent, prompt, **kw):
        calls.append(kw)
        if len(calls) == 1:  # сбой входа кандидата замены дописан после старта задания
            journal.append({"kind": "run", "agent": "hydrogen-agy", "status": "failed",
                            "reason": "auth", "ts": now - 60})
        return {**result, "workdir": str(tmp_path)}

    monkeypatch.setattr(hw_run, "_run_task_once", fake_once)
    monkeypatch.setattr(hw_run, "_finish_retry", lambda job, current, attempts, deferred: current)
    monkeypatch.setattr(hw_run, "_board_event", lambda *a, **kw: None)
    hw_run.run_task("glm-oc", "test")
    assert len(calls) == 2  # повтор состоялся
    assert len(reads) == 2  # старт задания + свежее чтение перед решением о повторе
    retry_plan = calls[1]["replacement_plan"]
    assert retry_plan["agent"] == "composer-cursor"  # hydrogen-agy отрезан сбоем входа между попытками
    assert any("hydrogen-agy" in line and "сбой входа (auth)" in line for line in retry_plan.get("limit_skips") or [])


def test_escalated_retry_kwargs_are_fresh_and_its_plan_skips_auth_failed_substitute(glm_env, tmp_path, monkeypatch):
    """Повтор после premature_finish идёт ступенью выше: replacement_plan нет, попытка 2 строит
    собственный план через _task_plan из СВОИХ kwargs. Кwargs попытки 2 несут свежие журнал/время
    (не снимок старта задания): сбой входа кандидата замены, дописанный между попытками, отсекается
    собственным планом повтора (limit_skips). Часы фиксированы, реального времени нет."""
    now = 1_800_000_000.0
    journal: list = []
    reads = []
    monkeypatch.setattr(hw_run.time, "time", lambda: now)
    monkeypatch.setattr(hw_run.hw_scores, "read_records", lambda: (reads.append(1), list(journal))[1])
    monkeypatch.setattr(hw_run.hw_limits, "active", lambda: {})
    blocked_key = hw_run.resolve_plan("glm-oc", task_mode="implementation")["quota_key"]
    monkeypatch.setattr(hw_run.hw_limits, "reason",
                        lambda key, blocks: "тест: месячный лимит" if key == blocked_key else None)
    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    result = {"status": "failed", "reason": "premature_finish",
              "agent": "glm-oc", "model_key": "zai-coding-plan/glm-5.4", "mode": "implementation",
              "task_type": "code", "effort": "low", "job_dir": str(tmp_path), "workdir": str(tmp_path)}
    calls = []

    def fake_once(agent, prompt, **kw):
        calls.append(kw)
        if len(calls) == 1:  # сбой входа кандидата замены дописан после старта задания
            journal.append({"kind": "run", "agent": "hydrogen-agy", "status": "failed",
                            "reason": "auth", "ts": now - 60})
            return {**result, "answer": "частичный ответ"}
        # Собственный план попытки 2 — то, что реальный _run_task_once делает со своими kwargs:
        plan = hw_run._task_plan(agent, kw.get("model"), kw.get("effort"), "code", "implementation",
                                 False, proposed=kw.get("effort_proposed"),
                                 auth_records=kw["auth_records"], auth_now=kw["auth_now"])
        return {**result, "plan_agent": plan["agent"], "plan_skips": plan.get("limit_skips"),
                "answer": "готово"}

    monkeypatch.setattr(hw_run, "_run_task_once", fake_once)
    monkeypatch.setattr(hw_run, "_finish_retry", lambda job, current, attempts, deferred: current)
    monkeypatch.setattr(hw_run, "_board_event", lambda *a, **kw: None)
    outcome = hw_run.run_task("glm-oc", "test")
    assert len(calls) == 2  # повтор состоялся ступенью выше, без замены
    assert calls[1]["effort_escalated"] is True and calls[1]["replacement_plan"] is None
    assert len(reads) == 2  # старт задания + свежее чтение перед решением о повторе
    assert calls[1]["auth_records"] == journal and calls[1]["auth_now"] == now  # свежие, не снимок старта
    assert outcome["plan_agent"] == "composer-cursor"  # hydrogen-agy отсечён планом самой попытки 2
    assert any("hydrogen-agy" in line and "сбой входа (auth)" in line for line in outcome["plan_skips"])


def test_journal_read_oserror_does_not_fail_explicit_agent(plain_env, monkeypatch):
    """OSError чтения журнала (например EIO на fstat/read, мимо ScoresError) не валит задание
    с явным --agent: нечитаемое хранилище — пустой журнал, запуск идёт."""
    fake(plain_env, "pi", _pi_says("Готово."))

    def broken():
        raise OSError("EIO")

    monkeypatch.setattr(hw_run.hw_scores, "read_records", broken)
    result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
    assert result["status"] == "ok" and result["reason"] is None


def _staged_pi(bin_dir, counter, failures=1):
    """Запуски 1..failures отвечают 1302 (поток pi), остальные — успех с моделью вызова."""
    rate = json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [],
                                                          "stopReason": "error", "errorMessage": ZAI_RATE}})
    fake(bin_dir, "pi", f'''
n=$(cat {counter})
echo $((n+1)) > {counter}
if [ "$n" -lt {failures} ]; then
  echo '{rate}'
  echo '{{"type":"agent_end"}}'
  exit 0
fi
model=""
prev=""
for a in "$@"; do
  [ "$prev" = "--model" ] && model="$a"
  prev="$a"
done
printf '{{"type":"message_end","message":{{"role":"assistant","model":"%s","content":[{{"type":"text","text":"ok"}}]}}}}\n' "$model"
echo '{{"type":"agent_end"}}'
''')


def _count_launches(monkeypatch, clis=("opencode2", "pi")):
    """Счётчик запусков программ (Popen ходит и на git-чтения): считаются только вызовы CLI."""
    started = []
    real_popen = hw_run.subprocess.Popen

    def counting_popen(*args, **kwargs):
        if args and Path(args[0][0]).name in clis:
            started.append(args[0])
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(hw_run.subprocess, "Popen", counting_popen)
    return started


def _refusal_asserts(result, started):
    """Отказ замены при объявленном ревью: один запуск, квитанция попытки 1 с пояснением."""
    assert len(started) == 1, f"expected a single launch, got {len(started)}: {[a[0] for a in started]}"
    assert result["status"] == "failed", f"result is {result}"
    assert result["reason"] == "rate_limited" and result["rate_limit_code"] == "1302"
    assert "substitution_refused" in result and "объявленном ревью" in result["substitution_refused"]
    assert "terra-pi" not in result["substitution_refused"]  # значения автора причина не повторяет
    assert "substituted_from" not in result and "traceback" not in result
    job = Path(result["job_dir"])
    assert hw_run.job_status(job)["state"] == "failed"
    assert hw_run.read_json(job / "result.json")["substitution_refused"] == result["substitution_refused"]
    assert not list(job.glob("attempt-*"))  # повтор не начинался: папки попыток нет


def test_1302_with_declared_review_refuses_the_substitution_before_the_retry(glm_env, tmp_path, monkeypatch):
    """При объявленном ревью (--reviews-author) у ступени вниз glm-5.3 допуска ADR 0002 без
    риска нет: план замены проверяется той же _check_review_plan до запуска повтора (на
    prev-rev отказ приходил уже из повтора, после подготовки попытки). Итог — квитанция
    попытки 1 с полем substitution_refused; без объявления ревью замена glm-5.3 живёт
    (test_1302_in_review_steps_down_to_a_reviewer_capable_model)."""
    counter = tmp_path / "oc_calls"
    counter.write_text("0")
    _staged_opencode2(glm_env, counter, tmp_path, export_model="zai-coding-plan/glm-5.3", variant="high",
                      failures=1)
    started = _count_launches(monkeypatch)
    result = hw_run.run_task("glm-oc", "task", task_mode="review", reviews_author="terra-pi",
                             workdir=tmp_path, timeout_s=120, start_timeout_s=5)
    _refusal_asserts(result, started)
    assert result["agent"] == "glm-oc" and result["model_key"] == "zai-coding-plan/glm-5.4"


def test_1302_with_declared_review_refuses_the_substitution_in_pi_too(glm_env, tmp_path, monkeypatch):
    """Тот же отказ ступени вниз при объявленном ревью у pi (glm-pi/glm-5.4). На настоящем
    реестре glm-5.4 у pi нет (рецепт семейства закреплён за glm-5.3), маршрут закрепляем
    копией реестра — как в test_launch_hint_and_substitution_agree_on_the_working_glm54_pi_review_route."""
    registry = yaml.safe_load(Path(hw_run.REPO_ROOT / "models.yaml").read_text())
    registry["families"]["glm"]["recipes"]["pi"]["models"]["glm-5.4"] = {
        "efforts": {"low": "low", "high": "high", "max": "max"}, "default_effort": "max"}
    registry_path = tmp_path / "models.yaml"
    registry_path.write_text(yaml.safe_dump(registry))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry_path))
    counter = tmp_path / "pi_calls"
    counter.write_text("0")
    _staged_pi(glm_env, counter, failures=1)
    started = _count_launches(monkeypatch)
    result = hw_run.run_task("glm-pi", "task", task_mode="review", model="glm-5.4",
                             reviews_author="terra-pi", workdir=tmp_path, timeout_s=120, start_timeout_s=5)
    _refusal_asserts(result, started)
    assert result["agent"] == "glm-pi" and result["model_key"] == "glm-5.4"


def test_1302_step_down_keeps_the_effort_reason(glm_env, tmp_path):
    """Круг 5 #679 (review Codex): план шага вниз строился без --effort-reason исходного запроса —
    при --effort max --effort-reason … причина терялась и появлялось предупреждение «явный max
    без причины». Причина доезжает до квитанции, request.json и записи оценки; предупреждения нет."""
    counter = tmp_path / "oc_calls"
    counter.write_text("0")
    _staged_opencode2(glm_env, counter, tmp_path, export_model="zai-coding-plan/glm-5.3", variant="max")
    reason = "жёсткая задача T-1"
    result = hw_run.run_task("glm-oc", "task", task_mode="implementation", workdir=tmp_path, task_type="large",
                             effort="max", effort_reason=reason, timeout_s=60, start_timeout_s=5)
    assert result["status"] == "ok", f"result is {result}"
    assert result["agent"] == "glm-oc" and result["model_key"] == "zai-coding-plan/glm-5.3"
    assert result["effort"] == "max" and result["effort_source"] == "explicit"
    assert result["effort_reason"] == reason
    assert not any("без причины" in note for note in result.get("warnings") or []), result.get("warnings")
    request = read(Path(result["job_dir"]), "request.json")
    assert request["effort_reason"] == reason and request["effort_named"] == "max"
    assert not any("без причины" in note for note in request.get("warnings") or []), request.get("warnings")
    runs = [row for row in hw_scores.read_records() if row.get("kind") == "run"]
    assert runs[-1].get("effort_reason") == reason


@pytest.mark.parametrize("calls, failures, status, models_on_attempts, archived", [
    (5, 5, "failed", ["zai-coding-plan/glm-5.4"] + ["zai-coding-plan/glm-5.3"] * 4, [1, 2, 3, 4]),
    (5, 4, "ok", ["zai-coding-plan/glm-5.4"] + ["zai-coding-plan/glm-5.3"] * 3, [1, 2, 3, 4]),
], ids=["junior_keeps_1302", "junior_recovers"])
def test_1302_after_step_down_keeps_the_growing_pauses(glm_env, tmp_path, monkeypatch, calls, failures, status,
                                                      models_on_attempts, archived):
    """Круг 5 #679 (review Codex): после шага вниз с glm-5.4 младшая модель тоже ответила 1302 —
    задание кончалось после одной попытки на ней, без пауз. Теперь 1302 младшей модели даёт те же
    нарастающие паузы 30/60/120 с (до трёх повторов на ней) и не делает новый шаг вниз: четвёртый
    подряд 1302 на ней — итог rate_limited, после третьей паузы попытка ещё может удаться; каждая
    попытка — в истории."""
    delays = []
    monkeypatch.setattr(hw_run, "_rate_limit_sleep", delays.append)
    counter = tmp_path / "oc_calls"
    counter.write_text("0")
    _staged_opencode2(glm_env, counter, tmp_path, export_model="zai-coding-plan/glm-5.3", variant="high",
                      failures=failures)
    result = hw_run.run_task("glm-oc", "task", task_mode="implementation", workdir=tmp_path, task_type="large",
                             timeout_s=600, start_timeout_s=5)
    assert result["status"] == status, f"result is {result}"
    assert delays == [30, 60, 120]
    assert counter.read_text().strip() == str(calls)  # шаг вниз — сразу, без паузы
    assert result["agent"] == "glm-oc" and result["model_key"] == "zai-coding-plan/glm-5.3"
    assert result["substitution_reason"] == "rate_limit 1302"
    assert [attempt["model_key"] for attempt in result["attempts"]] == models_on_attempts
    job = Path(result["job_dir"])
    assert hw_run.job_status(job)["state"] == ("failed" if status == "failed" else "done")
    assert sorted(int(folder.name.split("-")[1]) for folder in job.glob("attempt-*")) == archived  # каждый 1302 — в архиве
    if status == "failed":
        assert result["reason"] == "rate_limited"
        assert [attempt["n"] for attempt in result["attempts"]] == [1, 2, 3, 4, 5]


def test_glm_1302_records_concurrent_running_count(fleet, tmp_path, monkeypatch):
    jobs = Path(fleet[0]).parent / "jobs"
    jobs.mkdir(mode=0o700, parents=True, exist_ok=True)  # private_directory требует 0700 независимо от umask
    for i in range(2):
        holder = jobs / f"job-holder-{i}"
        holder.mkdir(exist_ok=True)
        (holder / "status.json").write_text(json.dumps(
            {"state": "running", "pid": 9000 + i, "pid_start": 0, "runner_pid": 9000 + i, "runner_start": 0,
             "started_at": time.time()}))
        (holder / "request.json").write_text(json.dumps({
            "agent": "glm-pi", "provider": "zai-coding-cn",
            "workdir": str(tmp_path / f"other_{i}"), "task_mode": "review",
        }))
    monkeypatch.setattr(hw_run, "process_alive", lambda pid, *a, **k: 9000 <= pid < 9002)
    configure(fleet, error="", events=[
        {"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error",
                                            "errorMessage": ZAI_RATE}},
        {"type": "agent_end"},
    ])
    result = hw_run.run_task("glm-pi", "task", task_mode="implementation", workdir=tmp_path, timeout_s=5)
    assert result["reason"] == "rate_limited"
    assert result.get("rate_limit_1302_concurrent") == 3


def _hold_provider_job(jobs: Path, name: str, provider: str = "zai-coding-plan",
                       quota: str | None = "zcode"):
    jobs.mkdir(mode=0o700, parents=True, exist_ok=True)  # private_directory требует 0700 независимо от umask
    job = jobs / name
    job.mkdir(parents=True, exist_ok=True)
    (job / "status.json").write_text(json.dumps({
        "state": "running", "pid": 88001, "pid_start": 0, "runner_pid": 88001, "runner_start": 0,
        "started_at": time.time(),
    }))
    # quota — ключ слота в request.json; None — задание старого формата без поля (до круга 3 #679)
    (job / "request.json").write_text(json.dumps({
        "agent": "glm-oc", "provider": provider,
        "workdir": str(jobs.parent / f"other_{name}"), "task_mode": "review",
        **({"quota": quota} if quota is not None else {}),
    }))


def _own_job(jobs: Path) -> Path:
    """Каталог единственного собственного задания теста (держатели job-busy-* не в счёт)."""
    own = [job for job in jobs.glob("job-*") if not job.name.startswith("job-busy-")]
    assert len(own) == 1, own
    return own[0]


@pytest.mark.parametrize("slot_wait", [0.0, 0.3], ids=["zero", "short"])
def test_provider_slot_timeout_when_account_full(glm_env, tmp_path, monkeypatch, capsys, slot_wait):
    """Отказ по сроку ожидания слота: прежняя причина provider_slot_timeout и поля account,
    limit, concurrent_at_start, waited_s в итоге; в stderr — строка с действием (подождать
    дольше через --slot-wait или взять другую связку). 0 — отказ сразу, без пауз."""
    jobs = tmp_path / "jobs"
    for i in range(4):
        _hold_provider_job(jobs, f"job-busy-{i}")
    monkeypatch.setattr(hw_run, "process_alive", lambda pid, *a, **k: pid == 88001)
    counter = tmp_path / "n"
    counter.write_text("0")
    _staged_opencode2(glm_env, counter, tmp_path)
    result = hw_run.run_task("glm-oc", "task", task_mode="implementation", workdir=tmp_path,
                             slot_wait_s=slot_wait, timeout_s=10)
    assert result["status"] == "failed" and result["reason"] == "provider_slot_timeout"
    assert (result["account"], result["limit"], result["concurrent_at_start"]) == ("zcode", 4, 4)
    assert result["waited_s"] == pytest.approx(slot_wait, abs=0.05)  # шаг ≤ дедлайна
    err = capsys.readouterr().err
    assert "слот аккаунта zcode не освободился" in err
    assert "--slot-wait" in err and "другую связку" in err
    assert result["elapsed_s"] < 5
    assert counter.read_text() == "0"  # агент не запускался


def test_provider_slot_wait_then_start(glm_env, tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    for i in range(3):
        _hold_provider_job(jobs, f"job-busy-{i}")
    waits = []
    monkeypatch.setattr(hw_run, "_provider_slot_sleep", waits.append)
    monkeypatch.setattr(hw_run, "process_alive", lambda pid, *a, **k: pid == 88001)
    counter = tmp_path / "n"
    counter.write_text("0")
    _staged_opencode2(glm_env, counter, tmp_path)
    result = hw_run.run_task("glm-oc", "ok", task_mode="implementation", workdir=tmp_path,
                             start_timeout_s=30, timeout_s=30)
    assert result["status"] == "ok"
    assert waits == []


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf")], ids=["negative", "nan", "inf"])
def test_slot_wait_value_refused_before_job_creation(glm_env, tmp_path, bad):
    """Негодное ожидание слота — отказ до создания задания (потолок 7200 с проверяет флаг)."""
    with pytest.raises(hw_run.HwRunError, match=r"--slot-wait: конечное число"):
        hw_run.run_task("glm-pi", "hi", slot_wait_s=bad)
    assert not list(hw_run.jobs_root().glob("job-*"))


def test_slot_wait_cli_refuses_bad_value_and_plan_shows_it(glm_env, capsys):
    """CLI: негодное --slot-wait — отказ кодом 2 до создания задания; --plan-only показывает
    значение ожидания (умолчание 600, явное — как передано)."""
    assert hw_run.main(["task", "--agent", "glm-pi", "--plan-only", "hi"]) == 0
    assert json.loads(capsys.readouterr().out)["journal"]["slot_wait_s"] == hw_run.SLOT_WAIT_S
    assert hw_run.main(["task", "--agent", "glm-pi", "--plan-only", "--slot-wait", "0", "hi"]) == 0
    assert json.loads(capsys.readouterr().out)["journal"]["slot_wait_s"] == 0.0
    assert hw_run.main(["task", "--agent", "glm-pi", "--slot-wait", "9000", "hi"]) == 2
    assert "--slot-wait" in json.loads(capsys.readouterr().out)["reason"]
    assert not list(hw_run.jobs_root().glob("job-*"))


def test_advise_waits_for_a_slot_as_long_as_its_start_timeout(glm_env, monkeypatch, capsys):
    """advise задаёт срок ожидания слота своим --start-timeout (своего --slot-wait у него нет):
    потолок флага 7200 к нему не относится — ни отказа, ни урезания."""
    import hw_limits
    import limits as live_limits
    monkeypatch.setattr(hw_limits, "active", lambda: {})
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    seen = {}

    def fake_run_task(agent_id, prompt, **kwargs):
        seen.update(kwargs)
        return {"status": "failed", "reason": "stub"}

    monkeypatch.setattr(hw_run, "run_task", fake_run_task)
    assert hw_run.main(["advise", "--shell", "codex", "--start-timeout", "9000", "advice?"]) == 1
    assert seen["slot_wait_s"] == 9000
    assert "--slot-wait" not in json.loads(capsys.readouterr().out).get("reason", "")


def test_slot_wait_does_not_eat_the_model_work_limit(fleet, tmp_path, monkeypatch, capsys):
    """Ожидание слота не тратит предел работы модели: срок (timeout_s) отсчитывается от запуска
    агента, а не от начала задания. Слот занят 1.2 с — дольше предела работы (1 с): от начала
    задания предел убил бы агента до его первого вывода; от запуска — агент успевает ответить
    и завершиться. Пока ждём, stderr получает строку ожидания (аккаунт, занято/предел)."""
    jobs = tmp_path / "jobs"
    _hold_provider_job(jobs, "job-busy-0")
    monkeypatch.setenv("HW_RUN_ZCODE_CONCURRENT", "1")
    configure(fleet, failures=0)
    _holders_alive(monkeypatch)

    def hold_longer_than_the_work_limit(step):
        time.sleep(1.2)  # ожидание длиннее timeout_s — предел работы не должен его съедать
        hw_run.write_json(jobs / "job-busy-0" / "status.json", {"state": "done"})

    monkeypatch.setattr(hw_run, "_provider_slot_sleep", hold_longer_than_the_work_limit)
    judged, real = [], hw_run._premature_or_blocked
    monkeypatch.setattr(hw_run, "_premature_or_blocked",
                        lambda verdict, before, cwd, elapsed: judged.append(elapsed) or real(verdict, before, cwd, elapsed))
    began = time.time()
    result = hw_run.run_task("glm-pi", "ok", task_mode="implementation", workdir=committed_repo(tmp_path / "repo"),
                             timeout_s=1, slot_wait_s=30)
    total = time.time() - began
    assert result["status"] == "ok", f"result is {result}"
    assert result["slot_waited_s"] >= 1.2  # ожидание было, названо отдельно и в срок не вошло
    assert result["elapsed_s"] <= total - 1.2 + 0.02
    assert len(judged) == 1 and judged[0] <= total - 1.2 + 0.02  # детектор пустого финала — без очереди
    err = capsys.readouterr().err
    assert "слот аккаунта zcode занят (1/1)" in err and "осталось" in err


@pytest.mark.parametrize("reason,timeout,waits,retry_wait,limits", [
    ("rate_limited", 60, 40, 0, [60, 29]),
    ("premature_finish", 60, 65, 0, [60, 59]),
    ("rate_limited", 180, 40, 0, [180, 149, 88]),
    ("rate_limited", 180, 0, 40, [180, 149, 88]),  # очередь ждал повтор
])
def test_queue_time_is_not_taken_from_retries(glm_env, tmp_path, monkeypatch, reason, timeout, waits, retry_wait, limits):
    """Очередь за слотом — не время модели: остаток срока у повторов тот же, что без ожидания."""
    t, seen = [1000.0], []
    monkeypatch.setattr(hw_run.time, "monotonic", lambda: t[0])
    monkeypatch.setattr(hw_run, "_rate_limit_sleep", lambda s: t.__setitem__(0, t[0] + s))
    monkeypatch.setattr(hw_run, "_senior_1302", lambda result: False)
    job = tmp_path / "job-x"
    job.mkdir()

    def once(agent_id, prompt, **kwargs):
        seen.append(round(kwargs["timeout_s"]))
        queued = retry_wait if len(seen) == 2 else waits if len(seen) == 1 else 0
        t[0] += queued + 1
        done = len(seen) == len(limits)
        result = {"status": "ok" if done else "failed", "reason": None if done else reason, "rate_limit_code": "1302",
                  "job_dir": str(job), "job_id": job.name, "agent": "glm-pi", "elapsed_s": 1.0, "answer": "",
                  "workdir": str(tmp_path), "task_type": "code", "mode": "implementation",
                  **({"slot_waited_s": float(queued)} if queued else {})}
        hw_run.write_json(job / "status.json", {"state": "failed"})
        hw_run.write_json(job / "result.json", result)
        return result

    monkeypatch.setattr(hw_run, "_run_task_once", once)
    monkeypatch.setattr(hw_run, "_finish_retry", lambda job, current, attempts, deferred: current)
    result = hw_run.run_task("glm-pi", "ok", timeout_s=timeout)
    assert result["status"] == "ok" and seen == limits


def test_provider_slot_limits_config(monkeypatch):
    import provider_slots
    assert provider_slots.limit_for("zcode") == 4  # квота аккаунта: общая для zai-coding-plan и zai-coding-cn
    assert provider_slots.limit_for("anthropic") is None
    assert provider_slots.limit_for("zai-coding-plan") is None  # имя provider само по себе — не ключ предела
    monkeypatch.setenv("HW_RUN_ZCODE_CONCURRENT", "6")
    assert provider_slots.limit_for("zcode") == 6
    monkeypatch.setenv("HW_RUN_ANTHROPIC_CONCURRENT", "2")
    assert provider_slots.limit_for("anthropic") == 2


def test_provider_slot_account_key_and_legacy_request(glm_env):
    """Ключ слота — квота аккаунта из roster, если задана и не «none», иначе provider (как прежде).
    Задание старого формата (request.json без поля quota) сопоставляется с квотой по provider
    через roster — только если у provider одна квота."""
    import provider_slots
    key = provider_slots.account_key
    assert key("zcode", "zai-coding-plan") == "zcode" and key("zcode", "zai-coding-cn") == "zcode"
    assert key("none", "opencode") == "opencode"  # quota: none — не квота аккаунта
    assert key(None, "anthropic") == "anthropic" and key("", "anthropic") == "anthropic"
    assert key("zcode", None) == "zcode" and key(None, None) is None
    legacy = hw_run._legacy_slot_account
    assert legacy("zai-coding-plan") == "zcode" and legacy("zai-coding-cn") == "zcode"
    assert legacy("cursor") == "cursor"  # у одного provider несколько квот — сам provider
    assert legacy("opencode") == "opencode"  # quota: none
    assert legacy("no-such-provider") == "no-such-provider" and legacy(None) is None


def test_wait_for_slot_cancelled_before_record_returns_cancelled(tmp_path, monkeypatch):
    """Отмена пришла после проверки в начале цикла, до записи ожидания: под замком задания
    wait_for_slot видит cancelled и возвращает отмену — без записи provider_slot_wait поверх
    cancelled и без паузы."""
    import provider_slots
    monkeypatch.setenv("HW_RUN_TESTACC_CONCURRENT", "1")
    job, holder = tmp_path / "job-x", tmp_path / "job-busy-0"
    for folder in (job, holder):
        folder.mkdir()
    (holder / "request.json").write_text(json.dumps({"quota": "testacc", "provider": "p"}))
    (job / "status.json").write_text(json.dumps({"state": "cancelled", "reason": "cancelled"}))
    writes, sleeps = [], []
    slot = provider_slots.wait_for_slot(
        "testacc", job, "job-x", 0.5,
        cancelled=lambda: False,  # проверка в начале цикла отмены ещё не видела
        sleep=sleeps.append,
        list_jobs=lambda: [{"job_id": "job-busy-0", "state": "running"}],
        jobs_root=lambda: tmp_path, read_json=hw_run.read_json, write_json=lambda p, d: writes.append(d),
        legacy_account=hw_run._legacy_slot_account, status_lock=lambda: hw_run.job_lock(job),
    )
    assert slot == {"ok": False, "reason": "cancelled", "waited_s": 0.0, "account": "testacc"}
    assert writes == [] and sleeps == []
    assert hw_run.read_json(job / "status.json") == {"state": "cancelled", "reason": "cancelled"}


def test_provider_slot_waits_until_slot_freed(glm_env, tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    for i in range(4):
        _hold_provider_job(jobs, f"job-busy-{i}")
    busy_job = jobs / "job-busy-3"
    waits = []
    def fake_sleep(step):
        waits.append(step)
        (busy_job / "status.json").write_text(json.dumps({"state": "done"}))
    monkeypatch.setattr(hw_run, "_provider_slot_sleep", fake_sleep)
    monkeypatch.setattr(hw_run, "process_alive", lambda pid, *a, **k: pid == 88001)
    counter = tmp_path / "n"
    counter.write_text("1")
    _staged_opencode2(glm_env, counter, tmp_path, export_model="zai-coding-plan/glm-5.4", variant="high")
    result = hw_run.run_task("glm-oc", "ok", task_mode="implementation", workdir=tmp_path,
                             start_timeout_s=10, timeout_s=30)
    assert result["status"] == "ok", f"result is {result}"
    assert len(waits) == 1
    import hw_events
    events = list(hw_events.iter_events())
    assert any(e.get("reason") == "provider_slot_wait" for e in events)


def _holders_alive(monkeypatch):
    """process_alive: держатели слотов (pid 88001) живы, остальные — как есть: свой живой раннер
    и агент соседнего задания list_jobs должен видеть живыми, а не принимать за потерянные."""
    real_alive = hw_run.process_alive
    monkeypatch.setattr(hw_run, "process_alive",
                        lambda pid, *a, **k: pid == 88001 or real_alive(pid, *a, **k))


def _start(name: str, agent: str, workdir: Path, outcomes: dict, **kwargs) -> threading.Thread:
    """Поток одного запуска hw-run: итог или отказ — в outcomes[name], без исключения из потока."""
    def run() -> None:
        try:
            outcomes[name] = hw_run.run_task(agent, "ok", task_mode="implementation", workdir=workdir, **kwargs)
        except Exception as exc:  # noqa: BLE001 — отказ (замок, занятость) — в итог, решает тест
            outcomes[name] = {"refused": str(exc)}
    thread = threading.Thread(target=run, name=name)
    thread.start()
    return thread


def _states(jobs: Path) -> dict[str, str]:
    """job_id → сырое состояние status.json собственных заданий (держатели job-busy-* не в счёт)."""
    return {job.name: read(job, "status.json")["state"]
            for job in sorted(jobs.glob("job-*"))
            if not job.name.startswith("job-busy-") and (job / "status.json").exists()}


def _wait_states(jobs: Path, ready, timeout_s: float = 30.0) -> dict[str, str]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        states = _states(jobs)
        if ready(states):
            return states
        time.sleep(0.05)
    raise AssertionError(f"состояния не достигнуты за {timeout_s} с: {_states(jobs)}")


def test_provider_slot_wait_does_not_hold_the_tasks_lock(fleet, plain_env, tmp_path, monkeypatch):
    """Ожидание слота идёт без замка задач (регресс переноса #679: ожидание встало под замок
    до --start-timeout, и всякий второй запуск получал «замок задач занят»). Пока glm-oc ждёт
    слот zcode, запуск другого аккаунта (terra-pi: openai-codex, квота codex-pi) берёт замок,
    стартует и завершается; освободившийся слот получает ждущий — и тоже стартует."""
    jobs = tmp_path / "jobs"
    _hold_provider_job(jobs, "job-busy-0")
    configure(fleet, failures=0)  # fake pi fleet отвечает с первого вызова
    monkeypatch.setenv("HW_RUN_ZCODE_CONCURRENT", "1")
    monkeypatch.setattr(hw_run, "TASKS_LOCK_WAIT_S", 3.0)  # «замок занят» приходит быстро, а не через 45 с
    _holders_alive(monkeypatch)
    waiting, release = threading.Event(), threading.Event()

    def held_sleep(step):  # glm-oc стоит в ожидании слота, пока тест не освободит слот
        waiting.set()
        assert release.wait(timeout=30)

    monkeypatch.setattr(hw_run, "_provider_slot_sleep", held_sleep)
    counter = tmp_path / "n"
    counter.write_text("1")
    _staged_opencode2(plain_env, counter, tmp_path, export_model="zai-coding-plan/glm-5.4", variant="high")
    waiting_dir, other_dir = tmp_path / "waiting", tmp_path / "other"
    for folder in (waiting_dir, other_dir):
        folder.mkdir()
    outcomes = {}
    holder = _start("glm-oc", "glm-oc", waiting_dir, outcomes, start_timeout_s=30, timeout_s=30)
    assert waiting.wait(timeout=30)  # glm-oc в ожидании слота: аккаунт занят
    try:
        _start("terra-pi", "terra-pi", other_dir, outcomes, start_timeout_s=10, timeout_s=30).join(timeout=60)
    finally:
        (jobs / "job-busy-0" / "status.json").write_text(json.dumps({"state": "done"}))
        release.set()
        holder.join(timeout=60)
    assert not holder.is_alive()
    assert outcomes["terra-pi"].get("status") == "ok", outcomes["terra-pi"]  # не «замок задач занят»
    assert outcomes["glm-oc"].get("status") == "ok", outcomes["glm-oc"]  # слот освобождён — стартовал
    assert sorted(_states(jobs).values()) == ["done", "done"]


def test_two_starts_of_one_provider_take_the_free_slot_in_turn(glm_env, tmp_path, monkeypatch):
    """Два одновременных старта одного аккаунта при одном свободном слоте: стартует ровно
    один, второй ждёт слота (с отпущенным замком задач) и стартует, когда первый освободил
    слот. Счёт слотов и публикация running — одна критическая секция под замком: второй не
    проскакивает между счётом и запуском первого."""
    monkeypatch.setenv("HW_RUN_ZCODE_CONCURRENT", "1")
    gate = tmp_path / "gate"  # первый агент держит слот, пока тест не откроет шлюз
    fake_opencode2(glm_env, f"{OC_TEXT}\nwhile [ ! -e {gate} ]; do sleep 0.05; done\n",
                   export=export_json("zai-coding-plan/glm-5.4", variant="high"))
    waits = []
    waiting = threading.Event()

    def observed_sleep(step):  # шаг ожидания виден тесту; настоящий шаг короче, чтобы не тянуть тест
        waits.append(step)
        waiting.set()
        time.sleep(min(step, 0.05))

    monkeypatch.setattr(hw_run, "_provider_slot_sleep", observed_sleep)
    import provider_slots
    real_wait = provider_slots.wait_for_slot

    def slow_count(*args, **kwargs):
        # Окно между счётом слотов и запуском (job_lock, Popen, публикация running) сделано
        # видимым: без замка задач на этом отрезке второй считает первый ещё «starting»
        # (ожидание не считается) и стартует тоже.
        result = real_wait(*args, **kwargs)
        time.sleep(1.0)  # больше, чем шаг опроса замка (0,05 с) и подготовка второго старта
        return result

    monkeypatch.setattr(provider_slots, "wait_for_slot", slow_count)
    # Оба старта стоят в очереди на замок задач (его держит тест) и берутся за него одновременно:
    # иначе под нагрузкой второй приходит к замку, когда первый уже опубликовал running, и гонки нет.
    blocked: set[str] = set()
    real_fcntl = hw_run.fcntl

    class ObservedFcntl:
        def __getattr__(self, name):
            return getattr(real_fcntl, name)

        @staticmethod
        def flock(fd, op):
            try:
                return real_fcntl.flock(fd, op)
            except BlockingIOError:
                blocked.add(threading.current_thread().name)
                raise

    monkeypatch.setattr(hw_run, "fcntl", ObservedFcntl())
    jobs = tmp_path / "jobs"
    dirs = {name: tmp_path / name for name in ("a", "b")}
    for folder in dirs.values():
        folder.mkdir()
    outcomes = {}
    threads = []
    try:
        with hw_run.tasks_lock():
            threads = [_start(name, "glm-oc", folder, outcomes, start_timeout_s=30, timeout_s=30)
                       for name, folder in dirs.items()]
            deadline = time.monotonic() + 30
            while len(blocked) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert len(blocked) == 2, blocked  # оба упёрлись в занятый замок
        _wait_states(jobs, lambda states: sorted(states.values()) == ["running", "starting"])
        assert waiting.wait(timeout=30) and waits  # второй ждёт слота, а не замка задач
        assert sorted(_states(jobs).values()) == ["running", "starting"]  # стартовал ровно один
    finally:
        gate.touch()
        for thread in threads:
            thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    for name in dirs:
        assert outcomes[name].get("status") == "ok", outcomes[name]
    assert sorted(_states(jobs).values()) == ["done", "done"]


@pytest.mark.parametrize("old_request", [False, True], ids=["quota_in_request", "request_without_quota"])
def test_provider_slot_is_shared_by_account_quota(fleet, tmp_path, monkeypatch, old_request):
    """Слот считается по квоте аккаунта (hw_run.quota в roster), а не по provider: glm-oc
    (zai-coding-plan) и glm-pi (zai-coding-cn) тратят одну квоту zcode. Четыре идущих glm-oc и
    старт glm-pi — пятое задание на аккаунте, где предел 4 выбран после сбоя при пяти: glm-pi
    ждёт слот и стартует, когда слот освободился. Задание старого формата (request.json без
    поля quota) сопоставляется с квотой по provider через roster."""
    jobs = tmp_path / "jobs"
    for i in range(4):
        _hold_provider_job(jobs, f"job-busy-{i}", quota=None if old_request else "zcode")
    configure(fleet, failures=0)
    _holders_alive(monkeypatch)
    records = []

    def free_one_slot(step):  # запись ожидания видна тесту, затем слот освобождается
        records.append(read(_own_job(jobs), "status.json").get("provider_slot_wait"))
        hw_run.write_json(jobs / "job-busy-3" / "status.json", {"state": "done"})

    monkeypatch.setattr(hw_run, "_provider_slot_sleep", free_one_slot)
    result = hw_run.run_task("glm-pi", "ok", task_mode="implementation", workdir=tmp_path,
                             start_timeout_s=30, timeout_s=30)
    assert result["status"] == "ok", f"result is {result}"
    assert len(records) == 1, records  # ждал ровно до освобождения слота
    assert records[0] == {"account": "zcode", "limit": 4, "running_on_account": 4, "waited_s": 0.0}
    request = read(Path(result["job_dir"]), "request.json")
    assert request["provider"] == "zai-coding-cn" and request["quota"] == "zcode"


def test_retry_on_another_account_waits_for_its_slot(fleet, tmp_path, clock, monkeypatch):
    """Круг 5 #679 (review Codex): слот ждал только новый старт. Повтор с переходом на другой
    аккаунт (лестница квоты меняет provider/quota) стартовал на полном аккаунте пятым, а слот
    числился за исходным аккаунтом. Теперь повтор ждёт слот нового аккаунта как новый старт
    (счёт под замком задач, пауза без него), и request.json получает новые provider/quota."""
    jobs = tmp_path / "jobs"
    for i in range(4):
        _hold_provider_job(jobs, f"job-busy-{i}")  # аккаунт zcode полон
    configure(fleet, failures=1)  # попытка 1 — месячный лимит cursor-premium (сейчас 6.11), повтор — успех
    change_roster(fleet, lambda d: d["scoring"]["fallback"].update(code=["glm-pi"]))  # лестница квоты ведёт на glm-pi (zcode)
    _holders_alive(monkeypatch)
    seen = []

    def free_one_slot(step):  # запись ожидания видна тесту, затем слот освобождается
        seen.append((read(_own_job(jobs), "status.json").get("provider_slot_wait"),
                     json.loads(fleet[2].read_text())))  # что успел запустить раннер к этому моменту
        hw_run.write_json(jobs / "job-busy-3" / "status.json", {"state": "done"})

    monkeypatch.setattr(hw_run, "_provider_slot_sleep", free_one_slot)
    result = run(fleet, tmp_path, workdir=committed_repo(tmp_path / "repo"))
    assert result["status"] == "ok", f"result is {result}"
    assert result["agent"] == "glm-pi" and result["substituted_from"]["agent"] == "sonnet-cursor"
    assert len(seen) == 1, seen  # ждал ровно до освобождения слота
    wait, launched = seen[0]
    assert wait == {"account": "zcode", "limit": 4, "running_on_account": 4, "waited_s": 0.0}
    assert launched == [hw_run.resolve_plan("sonnet-cursor")["resolved_model_id"]]  # агент повтора не стартовал
    job = Path(result["job_dir"])
    request = read(job, "request.json")
    assert request["provider"] == "zai-coding-cn" and request["quota"] == "zcode"
    assert request["agent"] == "glm-pi" and request["substituted_from"] == result["substituted_from"]
    assert hw_run.read_json(job / "attempt-1/result.json")["reason"] == "limit"
    assert json.loads(fleet[2].read_text())[-1] == hw_run.resolve_plan("glm-pi")["resolved_model_id"]


def test_cancel_during_retry_slot_wait_keeps_job_cancelled(fleet, tmp_path, clock, monkeypatch):
    """Отмена во время ожидания слота повтора (тот же замок задания, что у нового старта): запись
    ожидания не затирает отмену, отменённый повтор не ждёт таймаута слота, агент повтора не
    запускается, итог — cancelled с историей попыток в квитанции и статусе. Слот остаётся полным:
    затёртая отмена ждала бы слот до таймаута (provider_slot_timeout), а не кончалась отменой."""
    jobs = tmp_path / "jobs"
    for i in range(4):
        _hold_provider_job(jobs, f"job-busy-{i}")
    configure(fleet, failures=1)
    change_roster(fleet, lambda d: d["scoring"]["fallback"].update(code=["glm-pi"]))
    _holders_alive(monkeypatch)
    at_record, cancel_done = threading.Event(), threading.Event()
    real_write_json = hw_run.write_json

    def record_then_write(path, data):
        # «Прочитано, ещё не записано»: отмена из другого потока, как cancel_job из другого процесса.
        if isinstance(data, dict) and "provider_slot_wait" in data:
            at_record.set()
            cancel_done.wait(timeout=1.0)
        real_write_json(path, data)

    monkeypatch.setattr(hw_run, "write_json", record_then_write)
    monkeypatch.setattr(hw_run, "_provider_slot_sleep", lambda step: time.sleep(min(step, 0.05)))

    def cancel_when_recorded():
        assert at_record.wait(timeout=30)
        hw_run.cancel_job(_own_job(jobs))
        cancel_done.set()

    canceller = threading.Thread(target=cancel_when_recorded, name="canceller")
    canceller.start()
    try:
        result = run(fleet, tmp_path, workdir=committed_repo(tmp_path / "repo"))
    finally:
        canceller.join(timeout=30)
    assert not canceller.is_alive()
    assert result["status"] == "failed" and result["reason"] == "cancelled", f"result is {result}"
    assert [attempt["reason"] for attempt in result["attempts"]] == ["limit"]
    job = Path(result["job_dir"])
    status = hw_run.read_json(job / "status.json")
    assert status["state"] == "cancelled" and status["attempts"] == result["attempts"]
    assert hw_run.read_json(job / "result.json")["reason"] == "cancelled"
    assert json.loads(fleet[2].read_text()) == [hw_run.resolve_plan("sonnet-cursor")["resolved_model_id"]]  # glm-pi не запускался


def test_1302_step_down_to_another_account_waits_for_its_slot(glm_env, tmp_path, monkeypatch):
    """То же для шага вниз: младшая связка уходит на другой аккаунт (в roster у неё другая
    квота) — повтор ждёт слот этого аккаунта, request.json показывает её provider/quota."""
    monkeypatch.setattr(hw_run.live_limits, "QUOTA_KEYS", (*hw_run.live_limits.QUOTA_KEYS, "zcode-flash"))
    data = yaml.safe_load((ROOT / "roster.yaml").read_text())
    next(entry for entry in data["models"] if entry["id"] == "glm-flash-oc")["hw_run"]["quota"] = "zcode-flash"
    roster = tmp_path / "roster-step.yaml"
    roster.write_text(yaml.safe_dump(data, allow_unicode=True))
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_RUN_ZCODE_FLASH_CONCURRENT", "1")
    jobs = tmp_path / "jobs"
    _hold_provider_job(jobs, "job-busy-0", quota="zcode-flash")  # аккаунт младшей связки полон
    _holders_alive(monkeypatch)
    seen = []

    def free_one_slot(step):
        seen.append(read(_own_job(jobs), "status.json").get("provider_slot_wait"))
        hw_run.write_json(jobs / "job-busy-0" / "status.json", {"state": "done"})

    monkeypatch.setattr(hw_run, "_provider_slot_sleep", free_one_slot)
    counter = tmp_path / "oc_calls"
    counter.write_text("0")
    _staged_opencode2(glm_env, counter, tmp_path, export_model="zai-coding-plan/glm-5.3-flash", variant="low")
    result = hw_run.run_task("glm-oc", "task", task_mode="implementation", workdir=tmp_path,
                             kind="chore", effort="low", timeout_s=60, start_timeout_s=5)
    assert result["status"] == "ok", f"result is {result}"
    assert result["agent"] == "glm-flash-oc" and result["substitution_reason"] == "rate_limit 1302"
    assert seen == [{"account": "zcode-flash", "limit": 1, "running_on_account": 1, "waited_s": 0.0}]
    request = read(Path(result["job_dir"]), "request.json")
    assert request["agent"] == "glm-flash-oc" and request["quota"] == "zcode-flash"
    assert request["provider"] == "zai-coding-plan"


@pytest.mark.parametrize("holder,old_request,waits", [
    ("zai-coding-plan", False, 0),  # слот zcode — другой аккаунт: в счёт не входит
    ("zai-coding-cn", True, 1),     # тот же provider: считается, как прежде
], ids=["other_account", "same_provider"])
def test_provider_slot_without_quota_counts_by_provider(fleet, tmp_path, monkeypatch, holder,
                                                        old_request, waits):
    """Исполнитель без квоты в roster — счёт по provider, как прежде: предел
    HW_RUN_<PROVIDER>_CONCURRENT, слоты других провайдеров и квоты zcode в счёт не входят."""
    def without_quota(data):  # у провайдера нет квоты ни у одного исполнителя roster
        for entry in data["models"]:
            if (entry.get("hw_run") or {}).get("provider") == "zai-coding-cn":
                entry["hw_run"].pop("quota")
    change_roster(fleet, without_quota)
    jobs = tmp_path / "jobs"
    _hold_provider_job(jobs, "job-busy-0", provider=holder, quota=None if old_request else "zcode")
    monkeypatch.setenv("HW_RUN_ZCODE_CONCURRENT", "1")
    monkeypatch.setenv("HW_RUN_ZAI_CODING_CN_CONCURRENT", "1")
    configure(fleet, failures=0)
    _holders_alive(monkeypatch)
    waits_seen = []

    def free_one_slot(step):
        waits_seen.append(step)
        hw_run.write_json(jobs / "job-busy-0" / "status.json", {"state": "done"})

    monkeypatch.setattr(hw_run, "_provider_slot_sleep", free_one_slot)
    result = hw_run.run_task("glm-pi", "ok", task_mode="implementation", workdir=tmp_path,
                             start_timeout_s=30, timeout_s=30)
    assert result["status"] == "ok", f"result is {result}"
    assert len(waits_seen) == waits
    assert read(Path(result["job_dir"]), "request.json")["quota"] is None


def test_cancel_during_slot_wait_record_keeps_job_cancelled(fleet, plain_env, tmp_path, monkeypatch):
    """Отмена во время ожидания слота (круг 3 #679, находка Codex): cancel_job пишет cancelled
    под замком задания, а запись ожидания provider_slot_wait шла по старому снимку status.json
    без замка и могла затереть cancelled — задание стартовало вопреки отмене. Теперь запись
    идёт под тем же замком и не пишется поверх cancelled. Отмена, пришедшая между чтением и
    записью статуса: задание не запускается, в status.json остаётся cancelled."""
    jobs = tmp_path / "jobs"
    for i in range(4):
        _hold_provider_job(jobs, f"job-busy-{i}")
    configure(fleet, failures=0)
    _holders_alive(monkeypatch)
    counter = tmp_path / "n"
    counter.write_text("1")
    _staged_opencode2(plain_env, counter, tmp_path, export_model="zai-coding-plan/glm-5.4", variant="high")
    at_record, cancel_done = threading.Event(), threading.Event()
    real_write_json = hw_run.write_json

    def record_then_write(path, data):
        # «Прочитано, ещё не записано»: отмена из другого потока, как cancel_job из другого процесса.
        # Под замком задания она ждёт записи (и не затирается); без замка успевает до записи.
        if isinstance(data, dict) and "provider_slot_wait" in data:
            at_record.set()
            cancel_done.wait(timeout=1.0)
        real_write_json(path, data)

    monkeypatch.setattr(hw_run, "write_json", record_then_write)
    monkeypatch.setattr(hw_run, "_provider_slot_sleep", lambda step: time.sleep(min(step, 0.05)))

    def cancel_when_recorded():
        assert at_record.wait(timeout=30)
        hw_run.cancel_job(_own_job(jobs))
        # слот свободен: затёртая отмена дала бы старт на следующем же счёте
        hw_run.write_json(jobs / "job-busy-3" / "status.json", {"state": "done"})
        cancel_done.set()

    canceller = threading.Thread(target=cancel_when_recorded, name="canceller")
    canceller.start()
    try:
        result = hw_run.run_task("glm-oc", "ok", task_mode="implementation", workdir=tmp_path,
                                 start_timeout_s=30, timeout_s=30)
    finally:
        canceller.join(timeout=30)
    assert not canceller.is_alive()
    assert result["status"] == "failed" and result["reason"] == "cancelled", f"result is {result}"
    assert hw_run.job_status(Path(result["job_dir"]))["state"] == "cancelled"
    assert counter.read_text() == "1"  # агент не запускался


def test_rate_limited_task_is_not_marked_as_exhausted_quota(fleet, tmp_path, clock, capsys, monkeypatch):
    marks = []
    monkeypatch.setattr(hw_run.live_limits, "mark_result", lambda *a, **k: marks.append(a) or False)
    configure(fleet, error="", events=[
        {"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error",
                                            "errorMessage": "429 rate limit"}},
        {"type": "agent_end"},
        {"type": "auto_retry_end", "success": False, "attempt": 3, "finalError": "429 rate limit"}])
    result = hw_run.run_task("glm-pi", "task", task_mode="implementation", workdir=tmp_path)
    assert result["status"] == "failed" and result["reason"] == "rate_limited"
    assert marks == [] and clock.active() == {}  # провайдер не помечен исчерпанным, блока нет
    assert "substituted_from" not in result and "limit_retry_safe" not in result  # агент не переключён
    assert any(r["available"] for r in hw_run.available_models("glm-pi"))  # models: не «квота исчерпана»
    assert hw_run.main(["models", "--agent", "glm-pi"]) == 0
    assert "лимит " not in capsys.readouterr().out
    assert hw_run.main(["limits"]) == 0
    assert "block " not in capsys.readouterr().out  # limits: не «квота 0%» до даты


@pytest.mark.parametrize("event", [
    {"type": "error", "message": ERROR},
    {"type": "result", "is_error": True, "error": ERROR},
])
def test_terminal_cursor_error_event_can_block(fleet, tmp_path, clock, event):
    configure(fleet, error="", events=[event])
    assert run(fleet, tmp_path)["reason"] == "limit"
    assert "cursor-premium" in clock.active()


def test_answer_only_is_not_evidence(fleet, tmp_path, clock):
    configure(fleet, failures=0, answer=ERROR)
    result = run(fleet, tmp_path)
    assert result["status"] == "ok"
    assert clock.active() == {}


def test_corrupt_or_unreadable_limits_fail_open_without_leaks(fleet, tmp_path, clock, capsys):
    clock.path().parent.mkdir(parents=True, mode=0o700)
    clock.path().write_text('{"API_TOKEN": "alice:demo@example.invalid"')
    configure(fleet, failures=0)
    assert run(fleet, tmp_path)["status"] == "ok"
    warning = capsys.readouterr().err
    assert "limits.json" in warning and "alice:demo" not in warning
    clock.path().unlink()
    clock.path().mkdir()
    assert run(fleet, tmp_path)["status"] == "ok"


@pytest.mark.parametrize("instant,active", [
    (dt.datetime(2026, 11, 25, 23, tzinfo=dt.timezone.utc), True),
    (dt.datetime(2026, 11, 26, 11, 59, tzinfo=dt.timezone.utc), True),
    (dt.datetime(2026, 11, 26, 12, tzinfo=dt.timezone.utc), False),
])
def test_expiry_uses_end_of_reset_day_utc_minus_12(clock, monkeypatch, instant, active):
    block(clock)
    monkeypatch.setattr(clock, "now", lambda: instant)
    assert ("cursor-premium" in clock.active()) is active


def test_real_error_on_reset_date_still_blocks(fleet, tmp_path, clock, monkeypatch):
    monkeypatch.setattr(clock, "now", lambda: dt.datetime(2026, 11, 25, 23, tzinfo=dt.timezone.utc))
    result = run(fleet, tmp_path)
    assert result["reason"] == "limit"
    assert clock.active()["cursor-premium"]["reset_date"] == "2026-11-25"


@pytest.mark.parametrize("days,valid", [(-1, False), (0, True), (40, True), (41, False)])
def test_monthly_reset_date_window_includes_today(days, valid):
    today = dt.date(2026, 11, 25)
    reset = today + dt.timedelta(days=days)
    error = ERROR.replace("11/25/2026", reset.strftime("%m/%d/%Y"))
    assert hw_run.monthly_limit_date(1, "", error, today) == (reset if valid else None)


def test_preblocked_task_substitutes_receipts_and_scores(fleet, tmp_path, clock, capsys, monkeypatch):
    # hermes стоит первым, но платный: заменяет только glm-pi (#1124), даже когда ключ и деньги есть
    monkeypatch.setattr(hw_run, "_hermes_fallback_reason", lambda _plan: None)
    block(clock)
    configure(fleet, failures=0)
    requested = hw_run.resolve_plan("sonnet-cursor")["model_key"]
    result = run(fleet, tmp_path, model=requested, effort="high")
    assert result["status"] == "ok" and result["reason"] is None
    assert result["agent"] == "composer-cursor"
    assert result["requested_model"] == requested
    assert result["substituted_from"] == {"agent": "sonnet-cursor", "model": requested}
    assert result["substitution_reason"] == "лимит cursor-premium до 25.11.2026"
    assert result["requested_effort"] is None
    composer = hw_run.resolve_plan("composer-cursor")
    assert json.loads(fleet[2].read_text()) == [composer["resolved_model_id"]]
    request = hw_run.read_json(Path(result["job_dir"]) / "request.json")
    for key in ("requested_model", "substituted_from", "substitution_reason", "model_key"):
        assert request[key] == result[key]
    assert capsys.readouterr().err == ("skip hermes: платная замена не для sonnet-cursor\nlimits: unavailable\n"
                                       "hw-run: sonnet-cursor недоступна (лимит cursor-premium до 25.11.2026), "
                                       "запускаю composer-cursor\n")
    assert (Path(result['job_dir']) / 'limits.log').read_text() == (
        'skip hermes: платная замена не для sonnet-cursor\nlimits: unavailable\n')
    assert hw_scores.read_records()[-1]["model"] == composer["model_key"]
    assert hw_scores.cmd_score(result["job_id"], "accept")["model"] == composer["model_key"]
    events = [json.loads(line) for line in (clock.path().parent / "events/events.jsonl").read_text().splitlines()]
    assert any(e["reason"] == "model_substitution" and e["class"] == "ok" for e in events)


@pytest.mark.parametrize("alias,canonical,model", [
    ("grok", "grok-cursor", "claude-sonnet-5-5-medium"),
    ("cursor-composer", "composer-cursor", "claude-opus-5-5-medium"),
    ("grok", "grok-cursor", "haiku-5.5-thinking"),
])
def test_legacy_override_uses_actual_cursor_model_pool(fleet, tmp_path, clock, capsys, alias, canonical, model):
    block(clock)
    configure(fleet, failures=0)
    assert hw_run.main(["task", "--agent", alias, "--model", model,
                        "--task-mode", "implementation", "--workdir", str(tmp_path), "task"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["agent"] == "composer-cursor"
    assert result["substituted_from"] == {"agent": canonical, "model": model}
    assert result["substitution_reason"] == "лимит cursor-premium до 25.11.2026"
    assert json.loads(fleet[2].read_text()) == [hw_run.resolve_plan("composer-cursor")["resolved_model_id"]]
    request = read(Path(result["job_dir"]), "request.json")
    assert (request["agent"], request["substituted_from"]) == ("composer-cursor", result["substituted_from"])
    assert hw_scores.read_records()[-1]["agent"] == "composer-cursor"


def test_legacy_grok_own_model_does_not_use_premium_pool(fleet, tmp_path, clock):
    block(clock)
    configure(fleet, failures=0)
    result = hw_run.run_task("grok", "task", task_mode="implementation", workdir=tmp_path)
    assert result["status"] == "ok" and result["agent"] == "grok-cursor"
    assert "substituted_from" not in result
    assert json.loads(fleet[2].read_text()) == [hw_run.resolve_plan("grok-cursor")["resolved_model_id"]]
    assert read(Path(result["job_dir"]), "request.json")["agent"] == "grok-cursor"
    assert hw_scores.read_records()[-1]["agent"] == "grok-cursor"


@pytest.mark.parametrize("effort,expected", [("ultra", "xhigh"), ("medium", "medium"), ("low", "low")])
def test_substitution_effort_nearest_lower(fleet, tmp_path, clock, effort, expected):
    block(clock)
    configure(fleet, failures=0)
    # Sonnet does not support ultra: validate the request's effort vocabulary,
    # but a blocked model's unsupported level must not prevent choosing a usable replacement.
    terra = hw_run.resolve_plan("terra-pi")["model_key"]
    change_roster(fleet, lambda d: d["scoring"]["fallback"].update(code=[f"terra-pi:{terra}"]))
    result = run(fleet, tmp_path, effort=effort)
    assert result["status"] == "ok"
    assert result["requested_effort"] == expected


def test_fallback_never_chooses_paid_fast_or_wrong_role(fleet, tmp_path, clock):
    """Paid (terra-pi), fast (sol-oc-fst, sol-oc-ufst) and worker-only routes (composer-cursor, the
    opencode2 luna-oc) are skipped; the review fallback is grok-cursor. The platform ban is gone (owner
    30.11), so a skipped opencode2 route is skipped by its role — a guard fake makes any regression
    visible without a real launch."""
    block(clock)
    configure(fleet, failures=0)
    guard = tmp_path / "bin" / "opencode2"
    guard.write_text("#!/bin/sh\necho 'unexpected opencode2 launch' >&2\nexit 97\n")
    guard.chmod(0o755)
    def changes(data):
        # paid in roster even if the registry were to admit it
        terra = next(e for e in data["models"] if e["id"] == "terra-pi")
        terra["cost"] = "paid"
        data["scoring"]["fallback"]["review"] = ["terra-pi", "sol-oc-fst", "sol-oc-ufst",
                                                "composer-cursor", "luna-oc", "grok-cursor"]
    change_roster(fleet, changes)
    result = hw_run.run_task("sonnet-cursor", "review", task_mode="review", workdir=tmp_path, fast_ok=True)
    assert result["status"] == "ok" and result["agent"] == "grok-cursor"


def test_fallback_admits_an_opencode2_reviewer_in_review(fleet, tmp_path, clock):
    """Owner 30.11: an opencode2 agent with the reviewer role is a review fallback; it runs
    `--standalone` (a private server), and its model proof is read the usual way."""
    block(clock)
    configure(fleet, failures=0)
    change_roster(fleet, lambda d: d["scoring"]["fallback"].update(review=["terra-oc", "grok-cursor"]))
    plan = hw_run.resolve_plan("terra-oc", effort="medium", task_mode="review")
    fake_opencode2(tmp_path / "bin", OC_TEXT,
                   export=export_json(model=plan["resolved_model_id"], variant=plan["native_effort_token"]))
    result = hw_run.run_task("sonnet-cursor", "review", task_mode="review", workdir=tmp_path, fast_ok=True)
    assert result["status"] == "ok" and result["agent"] == "terra-oc" and result["mode"] == "review"
    assert result["effort"] == "medium" and result["effort_match"] is True
    assert read(Path(result["job_dir"]), "command.json")["argv"][:3] == ["opencode2", "run", "--standalone"]


def test_no_fallback_refuses_before_launch(fleet, tmp_path, clock, capsys):
    block(clock)
    change_roster(fleet, lambda d: d["scoring"]["fallback"].update(code=["sonnet-cursor", "opus-cursor"]))
    assert hw_run.main(["task", "--agent", "sonnet-cursor", "--task-mode", "implementation",
                        "--workdir", str(tmp_path), "do task"]) == 2
    assert "нет разрешённой замены" in capsys.readouterr().out
    assert not fleet[2].exists()
    assert not list(hw_run.jobs_root().glob("job-*"))


def test_models_suggest_and_limits_clear(fleet, clock, capsys):
    block_sonnet_carriers(clock)
    assert hw_run.main(["models", "--agent", "sonnet-cursor"]) == 0
    assert "лимит cursor-premium до 25.11.2026" in capsys.readouterr().out
    sonnet = hw_run.resolve_plan("sonnet-cursor")["model_key"]
    grok = hw_run.resolve_plan("grok-cursor")["model_key"]
    change_roster(fleet, lambda d: d["scoring"]["ladder"].update(review=[sonnet, grok]))
    for fast in (False, True):
        hw_scores.cmd_suggest("review", prefer_speed=fast)
        output = capsys.readouterr().out
        assert f"модель={grok}" in output and "sonnet" not in output
    assert hw_run.main(["limits"]) == 0
    assert "cursor-premium" in capsys.readouterr().out
    assert hw_run.main(["limits", "clear", "cursor-premium"]) == 0
    assert hw_run.main(["limits", "clear", hw_run.resolve_plan("sonnet-claude")["quota_key"]]) == 0
    assert clock.active() == {}
    assert any(r["available"] for r in hw_run.available_models("sonnet-cursor"))


def test_suggest_uses_strongest_unblocked_model_below_threshold(fleet, clock, capsys):
    block_sonnet_carriers(clock)
    sonnet = hw_run.resolve_plan("sonnet-cursor")["model_key"]
    grok = hw_run.resolve_plan("grok-cursor")["model_key"]
    change_roster(fleet, lambda d: d["scoring"]["ladder"].update(review=[grok, sonnet]))
    for _ in range(5):
        hw_scores.append_record({"kind": "run", "agent": "grok", "model": grok, "effort": "xhigh",
                                 "task_type": "review", "status": "failed", "ts": hw_scores.time.time()})
    hw_scores.cmd_suggest("review")
    assert f"модель={grok}" in capsys.readouterr().out


def git_repo(path):
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path  # unborn HEAD is still a git workdir


def committed_repo(path):
    """Git-репозиторий с одним коммитом: снимку до запуска (детектор пустого завершения) и
    признаку limit_retry_safe нужны HEAD и status, совпадающие до и после запуска."""
    repo = git_repo(path)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "seed"], check=True)
    return repo


@pytest.mark.parametrize("failures,expected", [(1, "ok"), (3, "failed")])
def test_first_detection_retries_once_same_job(fleet, tmp_path, clock, failures, expected):
    repo = git_repo(tmp_path / "repo")
    configure(fleet, failures=failures)
    result = run(fleet, tmp_path, workdir=repo)
    assert result["status"] == expected
    assert len(json.loads(fleet[2].read_text())) == 2
    assert len(list(hw_run.jobs_root().glob("job-*"))) == 1
    job = Path(result["job_dir"])
    assert hw_run.job_status(job)["state"] == ("done" if expected == "ok" else "failed")
    assert hw_run.job_result(job)["job_id"] == result["job_id"]
    assert hw_run.read_json(job / "attempt-1/result.json")["reason"] == "limit"
    request = hw_run.read_json(job / "request.json")
    assert request["substituted_from"] == result["substituted_from"]
    assert request["requested_model"] == result["requested_model"]
    assert result["attempts"][0]["reason"] == "limit"


def test_changed_git_workdir_records_limit_without_retry(fleet, tmp_path, clock):
    repo = git_repo(tmp_path / "repo")
    configure(fleet, change=True)
    result = run(fleet, tmp_path, workdir=repo)
    assert result["reason"] == "limit"
    assert len(json.loads(fleet[2].read_text())) == 1
    assert "cursor-premium" in clock.active()


@pytest.mark.parametrize("case", ["dirty", "untracked_dir", "ignored", "ignored_new", "commit", "tool_call", "tools_used"])
def test_limit_retry_requires_no_tools_and_unchanged_head_and_status(fleet, tmp_path, clock, case):
    repo = git_repo(tmp_path / "repo")
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    (repo / "tracked.txt").write_text("original")
    (repo / ".gitignore").write_text("ignored.txt\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "initial"], check=True)
    if case == "dirty":
        (repo / "tracked.txt").write_text("already dirty")
        configure(fleet, edit_path="tracked.txt", events=[{"type": "tool_call", "subtype": "started"}])
    elif case == "untracked_dir":
        (repo / "untracked").mkdir()
        (repo / "untracked/file.txt").write_text("already untracked")
        configure(fleet, edit_path="untracked/file.txt", events=[{"type": "result", "tools_used": {"write": 1}}])
    elif case == "ignored":
        (repo / "ignored.txt").write_text("already ignored")
        configure(fleet, edit_path="ignored.txt", events=[{"type": "result", "tools_used": {"write": 1}}])
    elif case == "ignored_new":
        configure(fleet, edit_path="ignored.txt")  # --ignored must catch even unreported writes
    elif case == "commit":
        configure(fleet, change=True, commit=True)  # HEAD alone must prevent retry
    elif case == "tool_call":
        configure(fleet, events=[{"type": "tool_call", "subtype": "started"}])
    else:
        configure(fleet, events=[{"type": "result", "tools_used": 1}])
    before = hw_run._git_read(repo, "status", "--porcelain")
    result = run(fleet, tmp_path, workdir=repo)
    assert hw_run._git_read(repo, "status", "--porcelain") == before
    assert result["reason"] == "limit"
    assert len(json.loads(fleet[2].read_text())) == 1
    assert "cursor-premium" in clock.active()


@pytest.mark.parametrize("tools_used", [0, {}, {"read": 0}])
def test_zero_tool_counts_still_allow_limit_retry(fleet, tmp_path, clock, tools_used):
    repo = git_repo(tmp_path / "repo")
    configure(fleet, events=[{"type": "result", "tools_used": tools_used}])
    assert run(fleet, tmp_path, workdir=repo)["status"] == "ok"
    assert len(json.loads(fleet[2].read_text())) == 2


def test_tool_call_before_oversized_output_never_retries(fleet, tmp_path, clock, monkeypatch):
    """Сторож возврата Codex: tool_call в начале потока за лимитом чтения и датированный
    отказ Cursor в stderr. Чтение хвоста скрыло бы tool_call: limit_no_tools стал бы True
    и задание, уже что-то делавшее, повторилось бы. Поток за лимитом не читается вовсе:
    reason incomplete, повтора нет; на читаемом потоке с тем же раскладом tool_call виден
    и limit_no_tools False по той же причине. Лимит снижен — тот же класс, без 81 МБ на диск."""
    monkeypatch.setattr(hw_run, "PROOF_STDOUT_LIMIT_BYTES", 256)
    visible = hw_run.classify(
        "cursor-agent", 1,
        '{"type":"system","subtype":"init","model":"m"}\n{"type":"tool_call","subtype":"started"}\n',
        ERROR, None)
    assert visible["reason"] == "limit" and visible["limit_no_tools"] is False
    repo = git_repo(tmp_path / "repo")
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    (repo / "tracked.txt").write_text("original")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "initial"], check=True)
    configure(fleet, events=[{"type": "tool_call", "subtype": "started"}], pad=512)
    result = run(fleet, tmp_path, workdir=repo)
    assert result["status"] == "failed" and result["reason"] == "incomplete"
    assert len(json.loads(fleet[2].read_text())) == 1


def test_invalid_limit_record_does_not_discard_other_blocks(plain_env, clock):
    block(clock)
    target = clock.path()
    data = json.loads(target.read_text())
    data['bad'] = {'reset_date': 'invalid'}
    target.write_text(json.dumps(data))
    assert set(clock.active()) == {'cursor-premium'}
    assert clock.remember('other', dt.date(2026, 11, 25), 'job-source')
    assert set(json.loads(target.read_text())) == {'cursor-premium', 'other'}


def test_invalid_json_is_preserved_before_remember(plain_env, clock):
    target = clock.path()
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    target.write_text('{broken')
    assert clock.remember('other', dt.date(2026, 11, 25), 'job-source')
    assert target.with_name('limits.json.broken').read_text() == '{broken'
    assert set(clock.active()) == {'other'}
    target.write_text('broken again')
    assert clock.remember('other', dt.date(2026, 11, 25), 'job-source')
    assert target.with_name('limits.json.broken').read_text() == 'broken again'


def test_stdout_result_uses_larger_limit(fleet, tmp_path, monkeypatch):
    monkeypatch.setattr(hw_run.hw_scores, 'STDOUT_LIMIT_BYTES', 300)
    monkeypatch.setattr(hw_run, 'PROOF_STDOUT_LIMIT_BYTES', 1500)
    monkeypatch.setattr(hw_run, 'verify_runtime', lambda plan, verdict, *a, **k: (verdict, {}))
    configure(fleet, failures=0, answer='x' * 400)
    assert run(fleet, tmp_path)['status'] == 'ok'
    configure(fleet, answer='x' * 2000)
    result = run(fleet, tmp_path)
    assert result['status'] == 'failed' and result['reason'] == 'incomplete'


def test_loader_warns_and_skips_unknown_fallback(fleet):
    change_roster(fleet, lambda d: d["scoring"]["fallback"].update(code=["missing", "terra-pi:missing", "composer-cursor"]))
    warnings = []
    result = hw_scores.load_scoring(warn=warnings.append)
    assert result["fallback"]["code"] == ["composer-cursor"]
    assert len(warnings) == 2


def test_concurrent_writers_and_no_secret_persistence(tmp_path, clock, monkeypatch, capsys):
    monkeypatch.setenv("API_TOKEN", "alice:demo@example.invalid")
    code = ("import datetime as d, hw_limits; "
            "hw_limits.now = lambda: d.datetime(2026,11,6,tzinfo=d.timezone.utc); "
            "assert hw_limits.remember(__import__('sys').argv[1], d.date(2026,11,25), 'job-source')")
    children = [subprocess.Popen([sys.executable, "-c", code, key], cwd=Path(hw_run.__file__).parent,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                for key in ("pool-a", "pool-b")]
    for child in children:
        out, err = child.communicate(timeout=10)
        assert child.returncode == 0, err.decode()
        assert not out and not err
    assert set(clock.active()) == {"pool-a", "pool-b"}
    text = clock.path().read_text()
    assert "API_TOKEN" not in text and "alice:demo" not in text
    assert capsys.readouterr().err == ""


def test_explicit_effort_still_works_without_roster_default(fleet, tmp_path):
    configure(fleet, failures=0)
    def changes(data):
        entry = next(e for e in data["models"] if e["id"] == "sonnet-cursor")
        entry["hw_run"].pop("family")
        entry["hw_run"].update(default_model="claude-sonnet-5-5",
            models={"claude-sonnet-5-5": {"efforts": {"high": "claude-sonnet-5-5-high"}}})
    change_roster(fleet, changes)
    result = run(fleet, tmp_path, effort="high")
    assert result["status"] == "ok"


@pytest.mark.parametrize("kind", ["assistant", "text", "message_end", "result"])
def test_streamed_answer_text_is_not_service_evidence(clock, kind):
    output = json.dumps({"type": kind, "text": ERROR, "message": {"role": "assistant", "content": ERROR}})
    verdict = hw_run.classify("cursor-agent", 1, output, "", None)
    assert "limit_reset_date" not in verdict


def test_unicode_line_separator_in_assistant_quote_is_not_limit_evidence(fleet, tmp_path, clock):
    configure(fleet, error="", events=[{"type": "assistant", "message": {
        "role": "assistant", "content": "Quoted error:\u2028" + ERROR + "\u2028end quote"}}])
    result = run(fleet, tmp_path)
    assert result["rc"] == 1
    assert "limit_reset_date" not in result
    assert clock.active() == {}


def test_nonempty_answer_and_zero_exit_cannot_create_block(fleet, tmp_path, clock):
    configure(fleet, failures=0, answer=ERROR)
    result = run(fleet, tmp_path)
    assert result["status"] == "ok" and clock.active() == {}
    output = json.dumps({"type": "result", "result": "Partial answer", "is_error": True})
    verdict = hw_run.classify("cursor-agent", 1, output, ERROR, None)
    assert "limit_reset_date" not in verdict
    assert "limit_reset_date" not in hw_run.classify("cursor-agent", 0, "", ERROR, None)


def test_without_pool_only_actual_model_is_blocked(fleet, tmp_path, clock):
    def changes(data):
        next(e for e in data["models"] if e["id"] == "sonnet-cursor")["hw_run"].pop("quota_pool")
    change_roster(fleet, changes)
    run(fleet, tmp_path)
    assert set(clock.active()) == {"claude-sonnet-5-6"}
    assert any(r["available"] for r in hw_run.available_models("opus-cursor"))


@pytest.mark.parametrize("unsafe", ["symlink", "fifo", "schema"])
def test_unsafe_limits_file_fails_open(clock, tmp_path, unsafe, capsys):
    target = clock.path()
    target.parent.mkdir(parents=True, mode=0o700)
    if unsafe == "symlink":
        other = tmp_path / "unrelated"
        other.write_text("alice:demo@example.invalid")
        target.symlink_to(other)
    elif unsafe == "fifo":
        os.mkfifo(target)
    else:
        target.write_text(json.dumps({"pool": {"reset_date": "2026-11-25", "job_id": "alice:demo"}}))
    assert clock.active() == {}
    assert "limits.json" in capsys.readouterr().err


def test_cancellation_between_limit_attempts_prevents_second_launch(fleet, tmp_path, clock, monkeypatch):
    repo = git_repo(tmp_path / "repo")
    real_fallback = hw_run._fallback_plan
    def cancel(*args, **kwargs):
        plan = real_fallback(*args, **kwargs)
        job = next(hw_run.jobs_root().glob("job-*"))
        assert hw_run.job_status(job)["state"] == "running"
        hw_run.cancel_job(job)
        return plan
    monkeypatch.setattr(hw_run, "_fallback_plan", cancel)
    result = run(fleet, tmp_path, workdir=repo)
    assert result["reason"] == "cancelled"
    assert len(json.loads(fleet[2].read_text())) == 1
    assert hw_run.job_status(Path(result["job_dir"]))["state"] == "cancelled"


def _oc_two_messages(first: str, second: str) -> str:
    events = [{"type": "text", "part": {"text": first, "sessionID": "ses_1", "messageID": "msg_1"}},
              {"type": "step_finish", "part": {"reason": "tool-calls"}},
              {"type": "text", "part": {"text": second, "sessionID": "ses_1", "messageID": "msg_2"}},
              {"type": "step_finish", "part": {"reason": "stop"}}]
    return "".join(f"printf '%s\\n' {shlex.quote(json.dumps(e, ensure_ascii=False))}\n" for e in events)


OC_ANSWER_1 = "ВЕРДИКТ: ПРИНЯТО с заметками\nSHA: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n1. `a.py:1` · **заметка** · x"
OC_ANSWER_2 = "ВЕРДИКТ: ПРИНЯТО с заметками\nSHA: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n1. `a.py:1` · **заметка** · x, переписано"


@pytest.mark.parametrize("first,expected", [
    (OC_ANSWER_1, OC_ANSWER_2),                  # job-761fdf: два полных ответа
    ("reading", "reading" + OC_ANSWER_2),        # рабочая заметка — ответ остаётся склеенным
])
def test_review_answer_is_the_last_message(glm_env, tmp_path, first, expected):
    """REVIEW_LAST_MESSAGE: ревью берёт последнее сообщение, только если каждое раннее — полный
    ответ с тем же словом и SHA; иначе весь текст."""
    fake_opencode2(glm_env, _oc_two_messages(first, OC_ANSWER_2),
                   export=export_json("zai-coding-plan/glm-5.4", variant="high"))
    result = hw_run.run_task("glm-oc", "task", task_mode="review", workdir=tmp_path,
                             timeout_s=120, start_timeout_s=5)
    assert result["status"] == "ok", f"result is {result}"
    assert result["answer"] == expected
    assert "last_message_answer" not in read(Path(result["job_dir"]), "result.json")
    assert "earlier_messages" not in read(Path(result["job_dir"]), "result.json")


def test_monthly_retry_skips_hermes_refused_under_the_lock(fleet, tmp_path, clock, monkeypatch):
    """Замена посреди задания (#1124): предфильтр пустил hermes, а деньги под замком занял сосед —
    то же задание идёт к следующему кандидату, а не кончается отказом."""
    refused = []
    monkeypatch.setattr(hw_run, "_hermes_fallback_reason", lambda _plan: "потолок" if refused else None)
    monkeypatch.setattr(hw_run, "hermes_key_reason", lambda *_a: None)

    def admission(_model, job_id, **_kw):
        refused.append(job_id)
        raise hw_run.spend_cap.SpendError("потолок месяца")
    monkeypatch.setattr(hw_run.spend_cap, "admission", admission)
    configure(fleet, failures=1)
    def setup(data):
        data["scoring"]["fallback"].update(code=["hermes", "glm-pi"])
        next(m for m in data["models"] if m["id"] == "hermes")["hw_run"]["replaces"] = ["sonnet-cursor"]
    change_roster(fleet, setup)
    result = run(fleet, tmp_path, workdir=committed_repo(tmp_path / "repo"))
    assert (result["agent"], result["status"]) == ("glm-pi", "ok"), result
    assert refused == [result["job_id"]] and len(result["attempts"]) == 1
    assert hw_run.read_json(Path(result["job_dir"]) / "status.json")["state"] == "done"
