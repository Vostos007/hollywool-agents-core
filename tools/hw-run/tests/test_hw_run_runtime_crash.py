"""Классификация аварий рантайма (PR #600): pi-аварии дают runtime_crash, а не limit/auth.

Замечания Codex к кандидату prev-rev: кадр стека только с путём, строка
«throw er; // Unhandled 'error' event», Python разбирается первым, без среза строк,
перевод строки между потоками только у pi, README называет источники признаков у pi."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402
from test_hw_run import plain_env  # noqa: E401,F401
from test_hw_run_limits import configure, fleet, git_repo  # noqa: E401


def test_pi_user_and_tool_events_not_in_evidence_and_stack_coords_not_codes():
    stdout = "\n".join([
        json.dumps({"type": "message_start", "message": {"role": "user"}}),
        json.dumps({"type": "message_end", "message": {"role": "user", "content": [{"type": "text", "text": "rate-limit quota 429"}]}}),
        json.dumps({"type": "tool_execution_start", "toolName": "bash", "toolCallId": "call_1"}),
        json.dumps({"type": "tool_execution_end", "toolName": "bash", "toolCallId": "call_1", "result": "error 429"}),
        json.dumps({"type": "message_end", "message": {"role": "toolResult", "content": [{"type": "text", "text": "429"}]}}),
    ])
    stderr = """node:events:505
    throw er; // Unhandled 'error' event
    ^

AbortError: The operation was aborted
    at stream.<computed>.AbortError.cause (node:internal/streams/add-abort-signal:47:22)
    at x (file:///a/b.js:792:401)
"""
    verdict = hw_run.classify("pi", 1, stdout, stderr, None)
    assert verdict["status"] == "failed"
    assert verdict["reason"] == "runtime_crash"
    assert verdict.get("crash_signature") == "AbortError"


def test_pi_turn_end_tool_results_and_session_entries_are_not_evidence():
    # Найдено сверкой по архиву: у pi результаты инструментов лежат и в turn_end.toolResults
    # (роль assistant), а прочитанные файлы — в entry_appended; системный промпт — в message.sections.
    stdout = "\n".join([
        json.dumps({"type": "message_start", "message": {"role": "system", "sections": {"project_context": "rate limit 401"}}}),
        json.dumps({"type": "turn_end", "message": {"role": "assistant", "stopReason": "toolUse"},
                    "toolResults": [{"content": [{"type": "text", "text": "HTTP 429 quota login required"}]}]}),
        json.dumps({"type": "entry_appended", "entry": {"data": {"set": {"README.md": "rate limit 401"}}}}),
        json.dumps({"type": "message_update", "assistantMessageEvent": {"delta": "retry after 429"}}),
    ])
    stderr = "AbortError: The operation was aborted\n    at x (file:///a/b.js:1:1)\n"
    verdict = hw_run.classify("pi", 1, stdout, stderr, None)
    assert verdict["reason"] == "runtime_crash"


def test_pi_assistant_error_message_is_still_a_limit_or_auth():
    limit = json.dumps({"type": "message_end", "message": {
        "role": "assistant", "stopReason": "error", "errorMessage": "429: {\"code\":\"1308\"}"}})
    auth = json.dumps({"type": "turn_end", "message": {
        "role": "assistant", "stopReason": "error", "errorMessage": "401 Unauthorized"}})
    crash = "AbortError: The operation was aborted\n    at x (file:///a/b.js:1:1)\n"
    assert hw_run.classify("pi", 1, limit, crash, None)["reason"] == "limit"
    assert hw_run.classify("pi", 1, auth, "", None)["reason"] == "auth"

def test_python_traceback_line_429_is_runtime_crash_not_limit():
    stderr = """Traceback (most recent call last):
  File "pkg/mod.py", line 429, in run
    raise ValueError("unexpected error")
ValueError: unexpected error
"""
    verdict = hw_run.classify("pi", 1, "", stderr, None)
    assert verdict["status"] == "failed"
    assert verdict["reason"] == "runtime_crash"
    assert verdict.get("crash_signature") == "ValueError"


def test_classify_controls_preserved():
    # 1. Real limit pi — после #614 слова предела частоты в канале ошибок дают rate_limited
    # (пауза без смены агента), не limit (исчерпанная квота)
    stdout_pi = json.dumps({
        "type": "message_end",
        "message": {
            "role": "assistant",
            "stopReason": "error",
            "errorMessage": '429: {"error": {"message": "Rate limit exceeded"}}',
        },
    })
    v_pi = hw_run.classify("pi", 1, stdout_pi, "", None)
    assert v_pi["status"] == "failed" and v_pi["reason"] == "rate_limited"

    # 2. opencode2 type: error with rate limit — то же вычитание в rate_limited
    stdout_oc = json.dumps({"type": "error", "error": "rate limit exceeded"})
    v_oc = hw_run.classify("opencode2", 1, stdout_oc, "", None)
    assert v_oc["status"] == "failed" and v_oc["reason"] == "rate_limited"

    # 3. cursor error 401 + result is_error
    stdout_cur = "\n".join([
        json.dumps({"type": "system", "subtype": "init", "model": "test-model"}),
        json.dumps({"type": "error", "error": "401 Unauthorized"}),
        json.dumps({"type": "result", "is_error": True, "result": ""}),
    ])
    v_cur = hw_run.classify("cursor-agent", 1, stdout_cur, "", None)
    assert v_cur["status"] == "failed" and v_cur["reason"] == "auth"

    # 4. 401 Unauthorized in stderr
    v_err = hw_run.classify("pi", 1, "", "401 Unauthorized", None)
    assert v_err["status"] == "failed" and v_err["reason"] == "auth"

    # 5. agy status=ERROR + invalid model selection
    stdout_agy = json.dumps({"status": "ERROR", "error": "invalid model selection"})
    v_agy = hw_run.classify("agy", 1, stdout_agy, "", None)
    assert v_agy["status"] == "failed" and v_agy["reason"] == "model"


def test_runtime_crash_only_replaces_generic_exit_nonzero():
    stderr = """node:events:505
    throw er; // Unhandled 'error' event
    ^

AbortError: The operation was aborted
    at x (file:///a/b.js:10:20)
"""
    # If base reason is a limit-family one (rate_limited), runtime_crash does NOT appear
    v_limit = hw_run.classify("pi", 1, "", stderr + "\n429 rate limit", None)
    assert v_limit["reason"] == "rate_limited"
    assert "crash_signature" not in v_limit

    # If base reason is auth, runtime_crash does NOT appear
    v_auth = hw_run.classify("pi", 1, "", stderr + "\n401 Unauthorized", None)
    assert v_auth["reason"] == "auth"
    assert "crash_signature" not in v_auth

    # If kill_reason is passed, runtime_crash does NOT appear
    v_kill = hw_run.classify("pi", 1, "", stderr, "timeout")
    assert v_kill["reason"] == "timeout"
    assert "crash_signature" not in v_kill


def test_job_with_runtime_crash_fails_without_retry(fleet, tmp_path):
    repo = git_repo(tmp_path / "repo")
    crash_stderr = """node:events:505
    throw er; // Unhandled 'error' event
    ^

AbortError: The operation was aborted
    at x (file:///a/b.js:10:20)
"""
    configure(fleet, error=crash_stderr, failures=1)
    result = hw_run.run_task("glm-pi", "do task", task_mode="implementation",
                             timeout_s=15, start_timeout_s=5, workdir=repo)
    assert result["status"] == "failed"
    assert result["reason"] == "runtime_crash"
    assert result.get("crash_signature") == "AbortError"
    # Exactly one attempt, no retries
    calls = json.loads(fleet[2].read_text())
    assert len(calls) == 1


def test_pi_compaction_error_message_is_still_a_limit():
    # pi 1.5.2: отказ запроса суммаризации приходит в compaction_end.errorMessage без role.
    stdout = json.dumps({"type": "compaction_end", "errorMessage": "429: {\"code\":\"1308\"}"})
    assert hw_run.classify("pi", 1, stdout, "", None)["reason"] == "limit"


def test_stderr_and_stdout_evidence_do_not_glue_into_a_coordinate():
    limit = json.dumps({"type": "message_end", "message": {
        "role": "assistant", "stopReason": "error", "errorMessage": "429: {\"code\":\"1308\"}"}})
    auth = json.dumps({"type": "message_end", "message": {
        "role": "assistant", "stopReason": "error", "errorMessage": "401: denied"}})
    assert hw_run.classify("pi", 1, limit, "retry attempt 1:", None)["reason"] == "limit"
    assert hw_run.classify("pi", 1, auth, "warning", None)["reason"] == "auth"


def test_line_is_skipped_only_as_a_whole_word():
    assert hw_run.classify("pi", 1, "", "upstream pipeline 429", None)["reason"] == "limit"
    assert hw_run.classify("pi", 1, "", "HTTP 401", None)["reason"] == "auth"
    assert hw_run.classify("pi", 1, "", "status: 429", None)["reason"] == "limit"


@pytest.mark.parametrize("stderr", [
    "report: found 0 Uncaught exceptions",
    "Error budget is exhausted\n  at midnight",
    "missing configuration",
])
def test_ordinary_diagnostics_stay_exit_nonzero(stderr):
    assert hw_run.classify("pi", 1, "", stderr, None)["reason"] == "exit_nonzero"


def test_crash_scan_of_many_blank_lines_is_fast():
    import time
    started = time.monotonic()
    verdict = hw_run.classify("pi", 1, "", "\n" * 16000 + "missing configuration", None)
    assert verdict["reason"] == "exit_nonzero"
    assert time.monotonic() - started < 1.0


def test_crash_signature_is_the_class_whose_stack_follows():
    stderr = ("ValueError: optional input missing\n"
              "AbortError: The operation was aborted\n    at x (file:///a/b.js:1:1)\n")
    verdict = hw_run.classify("pi", 1, "", stderr, None)
    assert verdict["reason"] == "runtime_crash"
    assert verdict["crash_signature"] == "AbortError"


def test_plain_node_error_with_stack_is_a_crash():
    stderr = "Error: bad\n    at Object.<anonymous> (/srv/a.js:1:7)\n    at node:internal/main:2:3\n"
    verdict = hw_run.classify("pi", 1, "", stderr, None)
    assert (verdict["reason"], verdict["crash_signature"]) == ("runtime_crash", "Error")


def test_error_line_followed_by_prose_at_is_not_a_crash():
    assert hw_run.classify("pi", 1, "", "ConfigError: backup failed\n  at midnight", None)["reason"] == "exit_nonzero"


def test_pi_bedrock_status_in_diagnostics_is_rate_limited():
    stdout = json.dumps({"type": "message_end", "message": {
        "role": "assistant", "stopReason": "error", "errorMessage": "Throttling error: Too many requests",
        "diagnostics": [{"type": "provider_error", "details": {"status": 429}}]}})
    # #614: throttling — предел частоты (пауза), не исчерпанная квота
    assert hw_run.classify("pi", 1, stdout, "", None)["reason"] == "rate_limited"


def test_python_signature_ignores_notes_after_the_exception_line():
    stderr = ('Traceback (most recent call last):\n  File "w.py", line 3, in <module>\n'
              '    raise ValueError("crashed")\nValueError: crashed\nCleanupError: info\n')
    verdict = hw_run.classify("pi", 1, "", stderr, None)
    assert (verdict["reason"], verdict["crash_signature"]) == ("runtime_crash", "ValueError")


def test_long_error_class_name_is_still_a_crash():
    import hw_events
    name = "X" * 397 + "Error"
    stderr = f"{name}: boom\n    at f (file:///a.js:1:1)\n"
    verdict = hw_run.classify("pi", 1, "", stderr, None)
    # Имя класса распознаётся; в crash_signature уходит уже scrub_secrets (длинный
    # alphanumeric-пробег выглядит как токен и скрывается — та же чистка, что для github-токенов).
    assert verdict["reason"] == "runtime_crash"
    assert verdict["crash_signature"] == hw_events.scrub_secrets(name)


def test_time_like_frame_without_a_path_is_not_a_stack():
    # Codex к #600: «Error: backup failed» + «at 00:00:00» принималось за стек — кадр
    # обязан нести путь (/, \, node:, file:).
    assert hw_run.classify("pi", 1, "", "Error: backup failed\n  at 00:00:00\n", None)["reason"] == "exit_nonzero"


@pytest.mark.parametrize("frame", [
    "    at x (/srv/a.js:1:7)",
    "    at /srv/a.js:1:7",
    "    at f (node:internal/main:2:3)",
    "    at x (file:///a/b.js:792:401)",
    "    at f (C:\\a\\b.js:1:2)",
])
def test_frame_is_recognized_only_with_a_path(frame):
    verdict = hw_run.classify("pi", 1, "", f"AbortError: aborted\n{frame}\n", None)
    assert (verdict["reason"], verdict["crash_signature"]) == ("runtime_crash", "AbortError")


def test_unhandled_error_event_phrase_in_prose_is_not_a_crash():
    # Codex к #600: поиск подстроки «Unhandled 'error' event» хватал чужие предупреждения;
    # авария — только отдельная строка «throw er; // Unhandled 'error' event».
    stderr = "Warning: schedule noted an Unhandled 'error' event earlier\ncheck the logs\n"
    assert hw_run.classify("pi", 1, "", stderr, None)["reason"] == "exit_nonzero"


def test_throw_er_line_alone_is_a_crash():
    stderr = "node:events:505\n    throw er; // Unhandled 'error' event\n    ^\n"
    verdict = hw_run.classify("pi", 1, "", stderr, None)
    assert (verdict["reason"], verdict["crash_signature"]) == ("runtime_crash", "unknown")


def test_frame_longer_than_2000_chars_is_still_a_frame():
    # Codex к #600: срез строк до 2000 знаков прятал хвост кадра (путь:строка:столбец).
    frame = "    at f (" + "a/" * 1500 + "b.js:1:2)"
    assert len(frame) > 2000
    verdict = hw_run.classify("pi", 1, "", f"Error: boom\n{frame}\n", None)
    assert verdict["reason"] == "runtime_crash"


def test_crash_scan_of_hostile_megabyte_lines_is_fast():
    # Codex к #600: регулярки линейны и среза строк нет — враждебная строка в 1 МБ
    # разбирается меньше секунды.
    import time
    hostile = [
        "Error: " + "x" * 1_000_000 + "\n    at f (/a.js:1:1)",
        "    at " + "a " * 500_000,
        "    at f (" + "b:" * 500_000 + "1)",
        "a." * 500_000 + "Error: x\n    at f (/a.js:1:1)",
        "    at (" * 250_000,
        "x" + ":1" * 500_000,
    ]
    started = time.monotonic()
    for chunk in hostile:
        hw_run._runtime_crash_signature(chunk)
    assert time.monotonic() - started < 1.0


def test_add_note_with_node_stack_look_does_not_override_python():
    # Codex к #600: примечание add_note, похожее на Node-стек, подменяло класс Python —
    # при наличии Traceback Python разбирается первым.
    stderr = ('Traceback (most recent call last):\n  File "m.py", line 2, in <module>\n'
              '    raise ValueError("x")\nValueError: x\n'
              'Error: note that looks like a node stack\n    at fake (/note.js:1:1)\n')
    verdict = hw_run.classify("pi", 1, "", stderr, None)
    assert (verdict["reason"], verdict["crash_signature"]) == ("runtime_crash", "ValueError")


def test_bare_python_class_without_message_is_a_crash():
    stderr = ('Traceback (most recent call last):\n  File "t.py", line 5, in <module>\n'
              '    assert ok\nAssertionError\n')
    verdict = hw_run.classify("pi", 1, "", stderr, None)
    assert (verdict["reason"], verdict["crash_signature"]) == ("runtime_crash", "AssertionError")


def test_throw_new_error_line_is_a_crash_head():
    stderr = "throw new Error()\n    at Object.<anonymous> (/app/a.js:3:9)\n"
    verdict = hw_run.classify("pi", 1, "", stderr, None)
    assert (verdict["reason"], verdict["crash_signature"]) == ("runtime_crash", "Error")


def test_non_pi_streams_join_without_newline_as_in_main():
    # Codex к #600: перевод строки между stderr и stdout добавлен для pi («retry attempt 1:»
    # + «429» не должны склеиваться в координату); у agy и остальных склейка как в main:
    # «closing»+«429» не становится лимитом из-за перевода строки.
    assert hw_run.classify("agy", 1, "429", "closing", None)["reason"] == "exit_nonzero"


def test_readme_documents_pi_evidence_sources():
    # Codex к #600: README не называл diagnostics[].details.status и источники errorMessage.
    # prev-rev: роль больше не условие — названы errorMessage и diagnostics любых событий.
    text = (Path(hw_run.__file__).resolve().parent / "README.md").read_text(encoding="utf-8")
    assert "errorMessage" in text
    assert "diagnostics[].details.status" in text
    assert "compaction_end" in text
    assert "role: assistant" not in text


def test_http_codes_inside_stack_frames_are_not_limit_or_auth():
    # prev-rev: номер строки кадра («:429:1», «:401:1») принимался за HTTP-код.
    a = "AbortError\n  at "
    assert hw_run.classify("pi", 1, "", a + "/x.js:429:1", None)["reason"] == "runtime_crash"
    assert hw_run.classify("pi", 1, "", a + "/x.js:401:1", None)["reason"] == "runtime_crash"


def test_v8_frame_path_with_parentheses_is_a_crash():
    # prev-rev: скобки в пути ломали разбор кадра V8 → exit_nonzero вместо runtime_crash.
    stderr = "AbortError\n  at f (/x(y)/a.js:1:1)\n"
    verdict = hw_run.classify("pi", 1, "", stderr, None)
    assert (verdict["reason"], verdict.get("crash_signature")) == ("runtime_crash", "AbortError")


def test_first_traceback_wins_over_traceback_header_inside_note():
    # prev-rev: заголовок Traceback внутри add_note подменял класс Python на Error.
    stderr = (
        'Traceback (most recent call last):\n  File "a.py", line 1, in <module>\n'
        '    raise RuntimeError("x")\nRuntimeError: x\n'
        "Traceback (most recent call last):\nError: from note\n"
    )
    verdict = hw_run.classify("pi", 1, "", stderr, None)
    assert (verdict["reason"], verdict.get("crash_signature")) == ("runtime_crash", "RuntimeError")


def test_provider_limit_diagnostics_beat_crash_signature():
    # prev-rev: message_end с текстом «HTTP 429» и diagnostics status 429 + авария →
    # runtime_crash; на main — limit. Признаки лимита провайдера важнее аварии.
    stdout = json.dumps({
        "type": "message_end",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "HTTP 429"}],
            "diagnostics": [{"type": "provider_error", "details": {"status": 429}}],
        },
    })
    crash = "AbortError\n  at /x.js:1:1\n"
    assert hw_run.classify("pi", 1, stdout, crash, None)["reason"] == "limit"


def test_crash_signature_is_scrubbed_of_secrets():
    # prev-rev: crash_signature уходила в JSON/CLI без scrub_secrets.
    # Образец токена собираем из частей (no_secrets не должен видеть цельный префикс в исходнике).
    token = "gh" + "p_" + ("a" * 36)
    stderr = f"{token}Error\n  at /x.js:1:1\n"
    verdict = hw_run.classify("pi", 1, "", stderr, None)
    assert verdict["reason"] == "runtime_crash"
    assert token not in verdict.get("crash_signature", "")
    assert token not in json.dumps(verdict)


# --- возврат ревью agy-argon на prev-rev: один строгий распознаватель кадра V8 -----------------


@pytest.mark.parametrize("frame", [
    "  at f (/a::)",  # без номеров строки и столбца
    "  at s (1/2) (00:00:00)",  # проза со скобками и временем
    "  at the client (retry 1/2) (00:00:00)",
])
def test_prose_with_parentheses_and_time_is_not_a_stack_frame(frame):
    # prev-rev: кадр в скобках не требовал цифр и брал первую «(» после «at » — проза со
    # скобками и временем проходила за стек V8.
    assert hw_run.classify("pi", 1, "", f"Error: x\n{frame}", None)["reason"] == "exit_nonzero"


def test_bare_frame_path_with_spaces_is_a_frame():
    # prev-rev: путь с пробелом не виделся кадром — авария оставалась exit_nonzero, а «:429:1»
    # в таком кадре давал limit.
    assert hw_run.classify("pi", 1, "", "AbortError\n  at /a b/x.js:1:1", None)["reason"] == "runtime_crash"
    assert hw_run.classify("pi", 1, "", "AbortError\n  at /a b/x.js:429:1", None)["reason"] == "runtime_crash"


def test_node_crash_header_and_caret_lines_are_not_http_codes():
    # prev-rev: заголовок аварии Node «/x.js:429» над стеком принят за HTTP 429.
    verdict = hw_run.classify("pi", 1, "", "/x.js:429\nAbortError\n  at /x.js:429:1", None)
    assert (verdict["reason"], verdict["crash_signature"]) == ("runtime_crash", "AbortError")
    banner = ("/a b/x.js:401\n    throw new Error('boom');\n    ^^^\n\n"
              "Error: boom\n    at f (/a b/x.js:1:1)\n")
    assert hw_run.classify("pi", 1, "", banner, None)["reason"] == "runtime_crash"


@pytest.mark.parametrize("stderr, reason", [
    ("/x.js:429\nHTTP 401", "auth"),  # настоящий код рядом с заголовком аварии остаётся
    ("HTTP 429\n/x.js:429", "limit"),
    ("node:events:505\n401 Unauthorized\n    ^\n", "auth"),
])
def test_real_http_codes_next_to_crash_lines_still_win(stderr, reason):
    assert hw_run.classify("pi", 1, "", stderr, None)["reason"] == reason


def test_provider_error_of_another_event_survives_answer_with_same_text():
    # prev-rev: из признаков провайдера вычитался текст ответа и стирал errorMessage другого
    # события (compaction_end «HTTP 429» при ответе «HTTP 429») → runtime_crash вместо limit.
    stdout = "\n".join([
        json.dumps({"type": "message_end", "message": {
            "role": "assistant", "content": [{"type": "text", "text": "HTTP 429"}]}}),
        json.dumps({"type": "compaction_end", "errorMessage": "HTTP 429"}),
    ])
    assert hw_run.classify("pi", 1, stdout, "AbortError\n  at /x.js:1:1", None)["reason"] == "limit"


def test_codex_usage_limit_reached_in_error_message_is_limit():
    # Архив: errorMessage «The usage limit has been reached» без 429/quota — на main limit
    # ловился ложно из «Rate Limiting» в теле stdout; после сужения evidence до errorMessage
    # фраза провайдера сама должна давать limit (не stop_error).
    stdout = json.dumps({"type": "compaction_end",
                         "errorMessage": "Codex error: The usage limit has been reached"})
    assert hw_run.classify("pi", 0, stdout, "", None)["reason"] == "limit"


@pytest.mark.parametrize("event, reason", [
    ({"type": "message_end", "message": {"role": "toolResult", "errorMessage": "HTTP 401"}}, "auth"),
    ({"type": "agent_end", "role": "user", "errorMessage": "login required"}, "auth"),
    ({"type": "message_end", "message": {"role": "toolResult", "diagnostics": [{"details": {"status": 401}}]}},
     "auth"),
    ({"type": "auto_compaction_end", "diagnostics": [{"details": {"status": 429}}]}, "limit"),
])
def test_provider_refusal_is_read_from_every_event_with_error_message_or_diagnostics(event, reason):
    # Отказ провайдера ищется в errorMessage и diagnostics любого события pi — не только ответа
    # ассистента и события без роли.
    verdict = hw_run.classify("pi", 1, json.dumps(event), "", None)
    assert verdict["reason"] == reason


def test_answer_text_is_not_provider_evidence_even_without_subtraction():
    stdout = json.dumps({"type": "message_end", "message": {
        "role": "assistant", "content": [{"type": "text", "text": "HTTP 429 quota"}]}})
    stderr = "AbortError: The operation was aborted\n    at f (file:///a/b.js:1:1)\n"
    verdict = hw_run.classify("pi", 1, stdout, stderr, None)
    assert (verdict["reason"], verdict["crash_signature"]) == ("runtime_crash", "AbortError")


@pytest.mark.parametrize("factory, reason", [
    (lambda: "  at " + "(00:00:00) " * 100_000, "exit_nonzero"),
    (lambda: "  at " + "/x.js:429 " * 125_000, "limit"),  # «:429 » без столбца — не кадр
    (lambda: "  at " + "a(" * 500_000 + "1:1)", "exit_nonzero"),
    (lambda: "/x.js:" + "4" * 1_000_000, "exit_nonzero"),  # заголовок аварии
    (lambda: "  at " + "1" * 1_000_000 + ":1", "exit_nonzero"),
    (lambda: "^" * 1_000_000, "exit_nonzero"),  # строка с «^»
], ids=["parens_time", "bare_429", "nested_parens", "banner", "digit_path", "carets"])
def test_hostile_megabyte_crash_line_passes_in_under_a_second(factory, reason):
    # Враждебная строка 1 МБ: classify линейный (<1 с). Фабрика — чтобы pytest не держал
    # и не печатал мегабайт в id параметра при падении.
    import time
    chunk = factory()
    assert len(chunk) >= 1_000_000
    hw_run.classify("pi", 1, "", chunk[:200], None)  # прогрев, вне замера
    started = time.monotonic()
    verdict = hw_run.classify("pi", 1, "", chunk, None)
    assert time.monotonic() - started < 1.0
    assert verdict["reason"] == reason
