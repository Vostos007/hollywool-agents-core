"""Расход дочерних сессий Codex поверх квитанции корня (native_usage).

stdout `codex exec --json` несёт расход только корневого потока: сессии-потомки живут в
<home>/sessions/ГГГГ/ММ/ДД/rollout-*.jsonl и после задания прибавляются к квитанции
(docs/HW_RUN_SCORES.md, «native_usage»). Оффлайн: настоящий codex не запускается,
подменяется фейком, как в test_codex_claude_runtimes.py."""
import json
import os
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
from test_hw_run import fake, read  # noqa: E402
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)

ROOT = Path(__file__).resolve().parents[3]
# местный полдень: date.fromtimestamp этой же метки даёт ту же дату 2026-11-30
DAY = datetime(2026, 11, 30, 12, 0).timestamp()


def meta(own: str, parent: str | None = None) -> dict:
    payload = {"id": own}
    if parent is not None:
        payload["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": parent}}}
    return {"type": "session_meta", "payload": payload}


def tokens(inp: int, out: int, cached: int = 0) -> dict:
    return {"type": "event_msg", "payload": {
        "type": "token_count",
        "info": {"total_token_usage": {"input_tokens": inp, "cached_input_tokens": cached,
                                       "cache_write_input_tokens": 0, "output_tokens": out,
                                       "reasoning_output_tokens": 0}}}}


def rollout(home: Path, name: str, *events: dict, day: str = "2026/11/30") -> Path:
    folder = home / "sessions" / day
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"rollout-2026-{name}.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return path


def receipt() -> dict:
    return {"version": 1, "partial": False,
            "totals": {"input": 100, "cache_read": 20, "cache_write": 0, "output": 30,
                       "reasoning_in_output": 6, "total": 150}}


def child_usage(home: Path, session: str = "root-1", start: float = DAY, end: float = DAY + 60):
    return hw_run._codex_child_usage(receipt(), home, session, start, end)


# --- единицы: чтение rollout-потомков ---------------------------------------------------------------


def test_child_and_grandchild_are_summed_and_a_foreign_session_is_not(tmp_path):
    """Замыкание от сессии корня: ребёнок, внук, чужая ветка не считается."""
    home = tmp_path / "codex-home"
    rollout(home, "child-1", meta("child-1", "root-1"), tokens(200, 40, cached=50))
    rollout(home, "child-2", meta("child-2", "child-1"), tokens(10, 4))
    rollout(home, "thread-9", meta("thread-9", "thread-8"), tokens(999, 999))
    usage = child_usage(home)
    assert usage == {"version": 1, "partial": False, "child_sessions": 2,
                     "totals": {"input": 260, "cache_read": 70, "cache_write": 0,
                                "output": 74, "reasoning_in_output": 6, "total": 404}}


def test_fork_second_session_meta_does_not_reidentify_the_file(tmp_path):
    """Fork-файл содержит вторую session_meta — копию родителя: сессию определяет только
    первая строка, копия не превращает файл в сессию родителя и не удваивает расход."""
    home = tmp_path / "codex-home"
    rollout(home, "child-1", meta("child-1", "root-1"), meta("root-1"),
            tokens(10, 4), tokens(20, 6))  # накопительный счётчик: берётся последнее
    usage = child_usage(home)
    assert usage == {"version": 1, "partial": False, "child_sessions": 1,
                     "totals": {"input": 120, "cache_read": 20, "cache_write": 0,
                                "output": 36, "reasoning_in_output": 6, "total": 176}}


def test_child_without_token_count_is_partial_but_measured_kept(tmp_path):
    home = tmp_path / "codex-home"
    rollout(home, "child-1", meta("child-1", "root-1"))
    usage = child_usage(home)
    assert usage == {"version": 1, "partial": True, "child_sessions": 1,
                     "totals": receipt()["totals"]}


def test_broken_token_count_line_is_partial_but_measured_kept(tmp_path):
    home = tmp_path / "codex-home"
    folder = home / "sessions" / "2026/11/30"
    folder.mkdir(parents=True)
    (folder / "rollout-2026-child-1.jsonl").write_text(
        json.dumps(meta("child-1", "root-1")) + "\n"
        + '{"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage": BROKEN\n'
        + json.dumps(tokens(10, 4)) + "\n", encoding="utf-8")
    usage = child_usage(home)
    assert usage["partial"] is True and usage["child_sessions"] == 1
    assert usage["totals"]["total"] == 150 + 14


def test_unusable_last_counter_keeps_the_previous_measurement(tmp_path):
    home = tmp_path / "codex-home"
    last = tokens(20, 6)
    del last["payload"]["info"]["total_token_usage"]["output_tokens"]
    rollout(home, "child-1", meta("child-1", "root-1"), tokens(10, 4), last)
    usage = child_usage(home)
    assert usage["partial"] is True and usage["totals"]["total"] == 150 + 14


@pytest.mark.parametrize("counter", [None, "totals", 5, [1, 2]])
def test_declared_non_object_counter_is_partial_but_measured_kept(tmp_path, counter):
    """total_token_usage объявлен, но не объект (строка/число/список/None): измерения в
    событии нет, попытка помечается неполной, прежнее годное измерение сохраняется."""
    home = tmp_path / "codex-home"
    event = {"type": "event_msg", "payload": {"type": "token_count",
                                              "info": {"total_token_usage": counter}}}
    rollout(home, "child-1", meta("child-1", "root-1"), tokens(10, 4), event)
    usage = child_usage(home)
    assert usage["partial"] is True and usage["child_sessions"] == 1
    assert usage["totals"]["total"] == 150 + 14


@pytest.mark.parametrize("info", [None, "absent"])
def test_token_count_without_info_is_an_ordinary_event_not_partial(tmp_path, info):
    """token_count с info: null или без info — обычные события Codex (лимиты): попытку
    неполной они не делают (ограда от расширения фильтра битых счётчиков на них)."""
    home = tmp_path / "codex-home"
    event = {"type": "event_msg", "payload": {"type": "token_count"}}
    if info is None:
        event["payload"]["info"] = None
    rollout(home, "child-1", meta("child-1", "root-1"), tokens(10, 4), event)
    usage = child_usage(home)
    assert usage == {"version": 1, "partial": False, "child_sessions": 1,
                     "totals": {"input": 110, "cache_read": 20, "cache_write": 0,
                                "output": 34, "reasoning_in_output": 6, "total": 164}}


@pytest.mark.parametrize("declared, partial", [(26, False), (999, True)])
def test_rollout_declared_total_tokens_is_cross_checked(tmp_path, declared, partial):
    """total_tokens в счётчике потомка сверяется с input_tokens + output_tokens (как
    declared_total у Pi): расхождение — негодный счётчик, прежнее измерение сохраняется."""
    home = tmp_path / "codex-home"
    last = tokens(20, 6)
    last["payload"]["info"]["total_token_usage"]["total_tokens"] = declared
    rollout(home, "child-1", meta("child-1", "root-1"), tokens(10, 4), last)
    usage = child_usage(home)
    assert usage["partial"] is partial and usage["child_sessions"] == 1
    assert usage["totals"]["total"] == 150 + (14 if partial else 26)


def test_overlong_session_meta_head_is_partial_but_measured_kept(tmp_path):
    """Первая строка session_meta длиннее предела чтения опознания: сессия не опознается
    (ValueError), вызывающий ставит partial; измеренный потомок сохраняется."""
    home = tmp_path / "codex-home"
    rollout(home, "child-1", meta("child-1", "root-1"), tokens(10, 4))
    big = meta("big-1", "root-1")
    big["payload"]["instructions"] = "x" * (hw_run.CODEX_ROLLOUT_LINE_LIMIT + 1)
    path = home / "sessions/2026/11/30/rollout-2026-big-1.jsonl"
    path.write_text(json.dumps(big) + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        hw_run._codex_rollout_link(path)
    usage = child_usage(home)
    assert usage["partial"] is True and usage["child_sessions"] == 1
    assert usage["totals"]["total"] == 150 + 14


def test_relative_codex_home_is_read_from_the_job_folder(tmp_path):
    env = {"CODEX_HOME": "own"}
    assert hw_run._codex_sessions_home(env, [], tmp_path / "job", tmp_path / "wd") == tmp_path / "wd" / "own"
    env = {"CODEX_HOME": str(tmp_path / "abs")}
    assert hw_run._codex_sessions_home(env, [], tmp_path / "job", tmp_path / "wd") == tmp_path / "abs"


def test_long_tool_line_then_token_count_stays_complete(tmp_path):
    """Строка в 2 МиБ с текстом инструмента — обычное дело в живых дочерних сессиях: она не
    событие расхода, не разбирается вовсе и не помечает измерение неполным; расход верный."""
    home = tmp_path / "codex-home"
    folder = home / "sessions" / "2026/11/30"
    folder.mkdir(parents=True)
    tool = {"type": "event_msg", "payload": {"type": "item.completed",
                                             "item": {"type": "tool_call",
                                                      "output": "x" * (2 * 1024 * 1024)
                                                                + ' saw "token_count" events'}}}
    with open(folder / "rollout-2026-child-1.jsonl", "wb") as fh:
        fh.write(json.dumps(meta("child-1", "root-1")).encode() + b"\n")
        fh.write(json.dumps(tool).encode() + b"\n")
        fh.write(json.dumps(tokens(10, 4)).encode() + b"\n")
    usage = child_usage(home)
    assert usage == {"version": 1, "partial": False, "child_sessions": 1,
                     "totals": {"input": 110, "cache_read": 20, "cache_write": 0,
                                "output": 34, "reasoning_in_output": 6, "total": 164}}


def test_child_file_over_the_reading_limit_is_partial_but_measured_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(hw_run.hw_scores, "STDOUT_LIMIT_BYTES", 64)
    home = tmp_path / "codex-home"
    rollout(home, "child-1", meta("child-1", "root-1"), tokens(10, 4))
    usage = child_usage(home)
    assert usage == {"version": 1, "partial": True, "child_sessions": 1,
                     "totals": receipt()["totals"]}


def test_unreadable_child_file_is_partial_and_other_children_are_kept(tmp_path):
    home = tmp_path / "codex-home"
    rollout(home, "child-1", meta("child-1", "root-1"), tokens(10, 4))
    closed = rollout(home, "child-2", meta("child-2", "root-1"), tokens(20, 6))
    closed.chmod(0)
    try:
        usage = child_usage(home)
    finally:
        closed.chmod(0o600)
    assert usage["partial"] is True and usage["child_sessions"] == 1
    assert usage["totals"]["total"] == 150 + 14


@pytest.mark.parametrize("head, partial", [("BROKEN\n", True), ("", False)])
def test_unidentified_file_is_partial_but_an_empty_new_one_is_not(tmp_path, head, partial):
    home = tmp_path / "codex-home"
    rollout(home, "child-1", meta("child-1", "root-1"), tokens(10, 4))
    (home / "sessions/2026/11/30/rollout-2026-x.jsonl").write_text(head)
    usage = child_usage(home)
    assert usage["partial"] is partial and usage["totals"]["total"] == 150 + 14


def test_read_failure_inside_one_child_keeps_the_others(tmp_path, monkeypatch):
    home = tmp_path / "codex-home"
    rollout(home, "child-1", meta("child-1", "root-1"), tokens(10, 4))
    rollout(home, "child-2", meta("child-2", "root-1"), tokens(20, 6), tokens(900, 9))
    real = hw_run.hw_scores._read_small

    class Failing:
        def __init__(self, handle):
            self.handle, self.lines = handle, 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()

        def readline(self, limit):
            self.lines += 1
            if self.lines == 3:
                raise OSError("I/O error")
            return self.handle.readline(limit)

    def read_small(path, limit):
        handle, size = real(path, limit)
        return (Failing(handle) if "child-2" in path.name else handle), size

    monkeypatch.setattr(hw_run.hw_scores, "_read_small", read_small)
    usage = child_usage(home)
    assert usage["partial"] is True and usage["child_sessions"] == 2
    assert usage["totals"]["total"] == 150 + 14 + 26


@pytest.mark.parametrize("own, child, total", [(True, True, 28), (False, True, 14), (True, False, 14), (False, False, None)])
def test_lost_root_usage_is_restored_from_journals_as_partial(tmp_path, own, child, total):
    """Ход корня сорвался: в stdout расхода нет, измеренное в журналах не теряется."""
    home = tmp_path / "codex-home"
    if own:
        rollout(home, "root-1", meta("root-1"), tokens(10, 4))
    if child:
        rollout(home, "child-1", meta("child-1", "root-1"), tokens(10, 4))
    rollout(home, "thread-9", meta("thread-9", "thread-8"), tokens(999, 999))
    usage = hw_run._codex_child_usage(None, home, "root-1", DAY, DAY + 60)
    if total is None:
        assert usage is None
        return
    assert usage["partial"] is True and usage["totals"]["total"] == total
    assert usage.get("child_sessions") == (1 if child else None)


def test_missing_sessions_folder_keeps_the_root_receipt(tmp_path):
    usage = child_usage(tmp_path / "codex-home")
    assert usage == receipt() and "child_sessions" not in usage


def test_unreadable_day_folder_is_partial_and_keeps_the_root(tmp_path):
    home = tmp_path / "codex-home"
    folder = home / "sessions" / "2026/11/30"
    folder.mkdir(parents=True)
    rollout(home, "child-1", meta("child-1", "root-1"), tokens(10, 4))
    folder.chmod(0)
    try:
        usage = child_usage(home)
    finally:
        folder.chmod(0o700)
    assert usage == {"version": 1, "partial": True, "totals": receipt()["totals"]}


# --- запуск: квитанция задания ---------------------------------------------------------------------


@pytest.fixture
def canon(monkeypatch):
    monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(ROOT / "models.yaml"))
    monkeypatch.delenv("HW_RUN_MODELS_DISCOVERED", raising=False)


@pytest.fixture
def fake_codex(canon, monkeypatch, tmp_path):
    """Подменной codex: ответ в -o файл, события exec --json в stdout, rollout корня и
    потомков (ребёнок через source.subagent, внук через parent_thread_id, чужая ветка)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "codex-home"
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path / "jobs"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    fake(bin_dir, "codex", r'''
        while [ $# -gt 0 ]; do
          case "$1" in -o) output="$2"; shift;; esac
          shift
        done
        dir="$CODEX_HOME/sessions/$(date +%Y/%m/%d)"
        mkdir -p "$dir"
        printf '%s\n' \
          '{"type":"session_meta","payload":{"id":"root-1"}}' \
          '{"type":"turn_context","payload":{"model":"gpt-6.2-sol","effort":"high"}}' \
          '{"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":{"input_tokens":100,"cached_input_tokens":20,"cache_write_input_tokens":0,"output_tokens":30,"reasoning_output_tokens":6}}}}' \
          > "$dir/rollout-2026-root-1.jsonl"
        printf '%s\n' \
          '{"type":"session_meta","payload":{"id":"child-1","source":{"subagent":{"thread_spawn":{"parent_thread_id":"root-1"}}}}}' \
          '{"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":{"input_tokens":200,"cached_input_tokens":50,"cache_write_input_tokens":0,"output_tokens":40,"reasoning_output_tokens":0}}}}' \
          > "$dir/rollout-2026-child-1.jsonl"
        printf '%s\n' \
          '{"type":"session_meta","payload":{"id":"child-2","parent_thread_id":"child-1"}}' \
          '{"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":{"input_tokens":10,"cached_input_tokens":0,"cache_write_input_tokens":0,"output_tokens":4,"reasoning_output_tokens":0}}}}' \
          > "$dir/rollout-2026-child-2.jsonl"
        printf '%s\n' \
          '{"type":"session_meta","payload":{"id":"thread-9","parent_thread_id":"thread-8"}}' \
          '{"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":{"input_tokens":999,"cached_input_tokens":0,"cache_write_input_tokens":0,"output_tokens":999,"reasoning_output_tokens":0}}}}' \
          > "$dir/rollout-2026-thread-9.jsonl"
        printf 'done' > "$output"
        printf '%s\n' '{"type":"thread.started","thread_id":"root-1"}' \
          '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}' \
          '{"type":"turn.completed","usage":{"input_tokens":100,"cached_input_tokens":20,"cache_write_input_tokens":0,"output_tokens":30,"reasoning_output_tokens":6}}'
    ''')
    return work


def test_codex_task_receipt_sums_children_without_root_double_counting(fake_codex):
    """Живой путь запуска: расход корня из stdout (input без кеша), потомки из rollout-файлов
    той же домашней папки; собственный rollout корня и чужая ветка не считаются."""
    result = hw_run.run_task("sol-codex", "hello", effort="high",
                             workdir=fake_codex, task_mode="implementation")
    assert result["status"] == "ok" and result["answer"] == "done"
    usage = {"version": 1, "partial": False, "child_sessions": 2,
             "totals": {"input": 240, "cache_read": 70, "cache_write": 0,
                        "output": 74, "reasoning_in_output": 6, "total": 384}}
    assert result["native_usage"] == usage
    assert read(Path(result["job_dir"]), "result.json")["native_usage"] == usage


def test_usage_failure_never_changes_the_job_outcome(fake_codex, monkeypatch, capsys):
    """Сбой учёта потомков — только предупреждение в stderr: статус, ответ, код выхода и
    квитанция корня не меняются."""
    def boom(*args, **kwargs):
        raise RuntimeError("child usage broke")

    monkeypatch.setattr(hw_run, "_codex_child_usage", boom)
    code = hw_run.main(["task", "--agent", "sol-codex", "--task-mode", "implementation",
                        "--effort", "high", "--workdir", str(fake_codex), "--json", "hello"])
    printed = capsys.readouterr()
    result = json.loads(printed.out)
    assert code == 0 and result["status"] == "ok" and result["answer"] == "done"
    assert result["native_usage"] == {"version": 1, "partial": False,
                                      "totals": {"input": 80, "cache_read": 20, "cache_write": 0,
                                                 "output": 30, "reasoning_in_output": 6,
                                                 "total": 130}}
    assert "расход не измерен (RuntimeError)" in printed.err


def test_failed_root_turn_keeps_measured_children(fake_codex, tmp_path):
    binary = tmp_path / "bin" / "codex"
    text = binary.read_text()
    start = text.index('{"type":"turn.completed"')
    binary.write_text(text[:start] + '{"type":"turn.failed","error":{"message":"boom"}}' + text[text.index("'", start):]
                      + "\nexit 1\n")
    result = hw_run.run_task("sol-codex", "hello", effort="high",
                             workdir=fake_codex, task_mode="implementation")
    assert result["status"] != "ok"
    assert result["native_usage"]["partial"] is True
    assert result["native_usage"]["child_sessions"] == 2
    assert result["native_usage"]["totals"]["total"] == 384
