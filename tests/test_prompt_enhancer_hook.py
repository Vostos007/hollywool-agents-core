"""Тесты hooks/prompt_enhancer_hook.py (триггер ++ в любом месте, Codex и AGY)."""
from __future__ import annotations

import io
import json
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hooks import prompt_enhancer_hook as pe  # noqa: E402


def test_manual_request_triggers_anywhere_and_strips_marker():
    assert pe.manual_request("++ почини ETA") == "почини ETA"
    assert pe.manual_request("   ++почини ETA  ") == "почини ETA"
    assert pe.manual_request("почини ETA ++") == "почини ETA"
    assert pe.manual_request("почини ETA++") == "почини ETA"
    assert pe.manual_request("почини ++ ETA") == "почини ETA"
    assert pe.manual_request("почини++ETA") == "почини ETA"
    assert pe.manual_request("почини++ ETA") == "почини ETA"
    assert pe.manual_request("почини ++ETA") == "почини ETA"
    assert pe.manual_request("++ почини\nвторая строка++") == "почини\nвторая строка"


def test_manual_request_ignores_code_urls_diffs_cpp_and_bare():
    assert pe.manual_request("почини C++ сборку") is None
    assert pe.manual_request("перейди на C++17 и libstdc++6") is None
    assert pe.manual_request("почини g++ и libstdc++") is None
    assert pe.manual_request("почини C++ сборку ++") == "почини C++ сборку"
    assert pe.manual_request("почини `i++` в цикле") is None
    assert pe.manual_request("read ``j++``") is None
    assert pe.manual_request("``a`b```c` i++``") is None
    assert pe.manual_request("`line1\ni++`") is None
    assert pe.manual_request("литерал `\n\nпочини++\n\nлитерал `") == "литерал `\n\nпочини\n\nлитерал `"
    assert pe.manual_request("```i++``` и почини++") == "```i++``` и почини"
    assert pe.manual_request("> ```\n> i++\n> ```") is None
    assert pe.manual_request("> ```\n> > ```\n> i++\n> ```") is None
    assert pe.manual_request("> ```\n> пример\n```cpp\ni++\n```") is None
    assert pe.manual_request("> ```\n> i++\n\nпочини++") == "> ```\n> i++\n\nпочини"
    assert pe.manual_request("```\r\ni++\r\n```\r\nпочини++") == "```\r\ni++\r\n```\r\nпочини"
    assert pe.manual_request('почини\n```\nconst fence = "```";\ni++\n```') is None
    assert pe.manual_request("++ почини\n```\n    i++\n```") == "почини\n```\n    i++\n```"
    assert pe.manual_request("--- a/f\n+++ b/f") is None
    assert pe.manual_request("открой https://example.com/a++b") is None
    assert pe.manual_request("открой HTTPS://example.com/a++b") is None
    assert pe.manual_request("открой https://example.com/(a)/b++c") is None
    assert pe.manual_request("открой <https://example.com/a++b>++") == "открой <https://example.com/a++b>"
    assert pe.manual_request("g++_репорт") == "g _репорт"
    assert pe.manual_request("𐐀++𐐁") == "𐐀 𐐁"
    assert pe.manual_request("> литерал `\n>\n> почини++\n>\n> литерал `") == "> литерал `\n>\n> почини\n>\n> литерал `"
    assert pe.manual_request("```cpp\n    ```\ni++\n```") is None
    assert pe.manual_request("- ```cpp\n  i++\n\nпочини++") == "- ```cpp\n  i++\n\nпочини"
    assert pe.manual_request("текст\n    ```cpp\nпочини++") == "текст\n    ```cpp\nпочини"
    assert pe.manual_request("Intro\n2. ```cpp\n   fix++") == "Intro\n2. ```cpp\n   fix"
    assert pe.manual_request("# Heading\n2. ~~~cpp\n   i++\n   ~~~") is None
    assert pe.manual_request("- - -\n2. ~~~cpp\n   i++\n   ~~~") is None
    assert pe.manual_request("- пример\n\n    ~~~cpp\n    i++\n    ~~~") is None
    assert pe.manual_request("> -\t~~~cpp\n>   i++\n>   ~~~") is None
    assert pe.manual_request("- ~~~cpp\n  i++\n  \t~~~\n  почини++") == "- ~~~cpp\n  i++\n  \t~~~\n  почини"
    assert pe.manual_request("+ почини") is None
    assert pe.manual_request("++") is None
    assert pe.manual_request("++   ") is None
    assert pe.manual_request("") is None


def test_parse_enhanced_extracts_task_and_restores_dropped_facts():
    raw = "[jev-pi-off] JEV_PI=off\n<task>\nЦель: починить расчёт.\n</task>"
    out = pe.parse_enhanced(raw, "почини tools/hw-run/hw_scores.py в #759")
    assert out is not None
    assert "Цель: починить расчёт." in out
    assert "tools/hw-run/hw_scores.py" in out
    assert "#759" in out


def test_format_hook_output_agy_visibility_note_only_for_antigravity():
    """AGY: шаг просит модель начать ответ «✨ enhancer:»; Codex/Claude — вывод без просьбы."""
    task = "Цель: починить расчёт ETA."
    agy_payload = json.loads(pe.format_hook_output(task, "antigravity"))
    assert list(agy_payload) == ["injectSteps"]
    step = agy_payload["injectSteps"][0]
    assert list(step) == ["systemMessage"]
    assert list(step["systemMessage"]) == ["systemMessage"]
    msg = step["systemMessage"]["systemMessage"]
    assert "Prompt Enhancer (++)" in msg
    assert task in msg
    assert "✨ enhancer:" in msg
    assert "строгого формата" in msg

    plain = pe.format_hook_output(task, None)
    assert "✨ enhancer:" not in plain
    assert "Prompt Enhancer (++)" in plain and task in plain
    assert pe.format_hook_output(task, "codex") == plain

    claude = pe.format_hook_output(task, "claude")
    assert claude == plain
    assert "✨ enhancer:" not in claude


def test_codex_and_agy_hook_io(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("PROMPT_ENHANCER_CHILD", raising=False)
    monkeypatch.delenv("HW_RUN_JOB_ID", raising=False)
    monkeypatch.setattr(pe, "_run_pi_enhancer", lambda draft, cwd: f"Цель: {draft}")

    # Codex: UserPromptSubmit -> plain stdout
    monkeypatch.delenv("HW_HOOK_FORMAT", raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"prompt": "сделай красиво++", "cwd": str(tmp_path)})))
    assert pe.main() == 0
    out = capsys.readouterr().out
    assert "Prompt Enhancer (++):" in out and "Цель: сделай красиво" in out

    # AGY: PreInvocation invocationNum=0 reads transcriptPath -> injectSteps JSON
    artifacts = tmp_path / "artifacts"
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        "null\n" + json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nпочини++баг\n</USER_REQUEST>"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HW_HOOK_FORMAT", "antigravity")
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps({"invocationNum": 0, "transcriptPath": str(transcript), "artifactDirectoryPath": str(artifacts), "conversationId": "conv-io", "cwd": str(tmp_path)})),
    )
    assert pe.main() == 0
    payload = json.loads(capsys.readouterr().out)
    msg = payload["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Цель: почини баг" in msg

    # AGY: invocationNum > 0 -> silent when the same USER_INPUT step was already processed
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps({"invocationNum": 1, "transcriptPath": str(transcript), "artifactDirectoryPath": str(artifacts), "conversationId": "conv-io"})),
    )
    assert pe.main() == 0
    assert capsys.readouterr().out == ""

    # Child / hw-run job guard -> silent
    monkeypatch.setenv("HW_RUN_JOB_ID", "job-123")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"prompt": "++тест"})))
    assert pe.main() == 0
    assert capsys.readouterr().out == ""


def _hook_env(monkeypatch, capsys, calls):
    monkeypatch.delenv("PROMPT_ENHANCER_CHILD", raising=False)
    monkeypatch.delenv("HW_RUN_JOB_ID", raising=False)

    def fake_enhancer(draft, cwd):
        calls.append(draft)
        return f"Цель: {draft}"

    monkeypatch.setattr(pe, "_run_pi_enhancer", fake_enhancer)

    def run(payload, fmt=None):
        monkeypatch.delenv("HW_HOOK_FORMAT", raising=False)
        if fmt:
            monkeypatch.setenv("HW_HOOK_FORMAT", fmt)
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        assert pe.main() == 0
        return capsys.readouterr().out

    return run


def _transcript(tmp_path, texts, name="transcript.jsonl"):
    p = tmp_path / name
    p.write_text(
        "".join(
            json.dumps({"type": "USER_INPUT", "content": f"<USER_REQUEST>\n{t}\n</USER_REQUEST>"}) + "\n"
            for t in texts
        ),
        encoding="utf-8",
    )
    return str(p)


@pytest.mark.parametrize(
    "case",
    ["codex_new_turn", "codex_steer", "codex_image", "agy_start", "agy_midturn", "agy_image"],
)
def test_enhancer_matrix_every_entry(tmp_path, monkeypatch, capsys, case):
    """Матрица «оркестратор × вход → enhancer вызван»: последняя посылка ячейки улучшена ровно один раз."""
    calls: list[str] = []
    run = _hook_env(monkeypatch, capsys, calls)
    artifacts = str(tmp_path / "artifacts")

    if case.startswith("codex"):
        prompt = {
            "codex_new_turn": "почини ETA++",
            "codex_steer": "фильтр не доработан++",
            "codex_image": "[Image #1] почини ETA++",
        }[case]
        out = run({"prompt": prompt, "cwd": str(tmp_path)})
        assert len(calls) == 1
    else:
        tp = _transcript(tmp_path, {
            "agy_start": ["почини++баг"],
            "agy_midturn": ["почини++ ETA"],
            "agy_image": ["[Image #1] почини++"],
        }[case])
        base = {
            "transcriptPath": tp,
            "artifactDirectoryPath": artifacts,
            "conversationId": "conv-matrix",
            "cwd": str(tmp_path),
        }
        if case == "agy_midturn":
            run({**base, "invocationNum": 0}, "antigravity")  # старт хода: шаг записан в состояние
            assert len(calls) == 1
            with open(tp, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nа фильтр не доработан++\n</USER_REQUEST>"}) + "\n")
            out = run({**base, "invocationNum": 2}, "antigravity")
            assert len(calls) == 2  # посреди хода улучшен ровно один новый шаг
        else:
            out = run({**base, "invocationNum": 0}, "antigravity")
            assert len(calls) == 1

    assert calls[-1]
    assert "Prompt Enhancer (++)" in out


def test_agy_midturn_guards_silent(tmp_path, monkeypatch, capsys):
    calls: list[str] = []
    run = _hook_env(monkeypatch, capsys, calls)
    artifacts = tmp_path / "artifacts"
    tp = _transcript(tmp_path, ["почини++баг"])
    base = {"transcriptPath": tp, "artifactDirectoryPath": str(artifacts), "conversationId": "conv-guards", "cwd": str(tmp_path)}

    # Выход 0 записывает шаг; вызов 3 с тем же USER_INPUT -> молчит, enhancer не вызван
    run({**base, "invocationNum": 0}, "antigravity")
    assert len(calls) == 1
    out = run({**base, "invocationNum": 3}, "antigravity")
    assert out == "" and len(calls) == 1

    # invocationNum > 0 без artifactDirectoryPath -> прежнее поведение: молчит
    tp2 = _transcript(tmp_path, ["почини++второй"], name="t2.jsonl")
    out = run({"invocationNum": 2, "transcriptPath": tp2, "conversationId": "conv-guards"}, "antigravity")
    assert out == "" and len(calls) == 1

    # Сообщение без ++ -> молчит, состояние не трогаем
    tp3 = _transcript(tmp_path, ["почини баг без триггера"], name="t3.jsonl")
    out = run({"invocationNum": 0, "transcriptPath": tp3, "artifactDirectoryPath": str(artifacts), "conversationId": "conv-noop"}, "antigravity")
    assert out == "" and len(calls) == 1

    # Битый файл состояния -> тихо, rc 0, ничего не улучшается
    (artifacts / "scratch" / ".prompt_enhancer_state.json").write_text("{не json", encoding="utf-8")
    tp4 = _transcript(tmp_path, ["а фильтр не доработан++"], name="t4.jsonl")
    out = run({"invocationNum": 2, "transcriptPath": tp4, "artifactDirectoryPath": str(artifacts), "conversationId": "conv-guards"}, "antigravity")
    assert out == "" and len(calls) == 1

    # Битые байты UTF-8 в файле состояния -> тихо, rc 0, ничего не улучшается
    (artifacts / "scratch" / ".prompt_enhancer_state.json").write_bytes(b"\xff\xfe{")
    tp5 = _transcript(tmp_path, ["и ещё одно++"], name="t5.jsonl")
    out = run({"invocationNum": 2, "transcriptPath": tp5, "artifactDirectoryPath": str(artifacts), "conversationId": "conv-guards"}, "antigravity")
    assert out == "" and len(calls) == 1


def test_safe_main_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("synthetic")
    monkeypatch.setattr(pe, "main", boom)
    assert pe._safe_main() == 0


def test_agy_data_only_steer_uses_text_sha_key(tmp_path, monkeypatch, capsys):
    """Шаг определяется sha256 текста запроса — без индекса строки транскрипта."""
    calls: list[str] = []
    run = _hook_env(monkeypatch, capsys, calls)
    base = {"artifactDirectoryPath": str(tmp_path / "artifacts"), "conversationId": "conv-sha", "cwd": str(tmp_path)}

    run({**base, "invocationNum": 0, "lastUserInput": "почини ETA++"}, "antigravity")
    assert len(calls) == 1

    # Тот же lastUserInput на новом вызове -> молчит
    out = run({**base, "invocationNum": 1, "lastUserInput": "почини ETA++"}, "antigravity")
    assert out == "" and len(calls) == 1

    # Новый текст посреди хода (steer через lastUserInput) -> улучшен
    out = run({**base, "invocationNum": 2, "lastUserInput": "а фильтр не доработан++"}, "antigravity")
    assert "Prompt Enhancer (++)" in out and len(calls) == 2


def test_agy_mid_turn_transcript_wins_over_stale_last_user_input(tmp_path, monkeypatch, capsys):
    """Посреди хода `lastUserInput` может остаться запросом начала хода: новый шаг берётся из транскрипта."""
    calls: list[str] = []
    run = _hook_env(monkeypatch, capsys, calls)
    base = {"artifactDirectoryPath": str(tmp_path / "artifacts"), "conversationId": "conv-stale", "cwd": str(tmp_path)}
    tp1 = _transcript(tmp_path, ["почини ETA++"], name="s1.jsonl")
    run({**base, "invocationNum": 0, "transcriptPath": tp1, "lastUserInput": "почини ETA++"}, "antigravity")
    assert len(calls) == 1
    tp2 = _transcript(tmp_path, ["почини ETA++", "а фильтр не доработан ++"], name="s1.jsonl")
    out = run({**base, "invocationNum": 3, "transcriptPath": tp2, "lastUserInput": "почини ETA++"}, "antigravity")
    assert "Prompt Enhancer (++)" in out and len(calls) == 2
    assert "фильтр не доработан" in calls[-1]


def test_agy_step_key_stable_when_transcript_window_expires(tmp_path, monkeypatch, capsys):
    """Сценарий ревьюера: USER_INPUT уходит за хвост в 100 строк — тот же запрос не улучшается второй раз.

    Ключ шага — sha256 текста (не индекс строки), поэтому дедуп держится и когда
    транскриптный хвост перестаёт видеть USER_INPUT, и когда `lastUserInput`
    отличается от транскриптного извлечения только краевыми пробелами.
    """
    calls: list[str] = []
    run = _hook_env(monkeypatch, capsys, calls)
    base = {"artifactDirectoryPath": str(tmp_path / "artifacts"), "conversationId": "conv-window", "cwd": str(tmp_path)}
    tp = tmp_path / "transcript.jsonl"
    tp.write_text(json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\ndemo++\n</USER_REQUEST>"}) + "\n", encoding="utf-8")
    user_line = tp.read_text(encoding="utf-8")

    out = run({**base, "invocationNum": 0, "transcriptPath": str(tp), "lastUserInput": "demo++"}, "antigravity")
    assert len(calls) == 1 and "Prompt Enhancer (++)" in out

    for extra in (100, 101):  # USER_INPUT (строка 0) вне 100-строчного хвоста — ключ не должен смениться
        tp.write_text(user_line + "{}\n" * extra, encoding="utf-8")
        out = run({**base, "invocationNum": 5, "transcriptPath": str(tp), "lastUserInput": "demo++"}, "antigravity")
        assert out == "" and len(calls) == 1

    # Тот же запрос из lastUserInput с краевыми пробелами — тот же ключ после strip()
    out = run({**base, "invocationNum": 6, "transcriptPath": str(tp), "lastUserInput": "demo++\n  "}, "antigravity")
    assert out == "" and len(calls) == 1


def test_agy_state_file_atomic_and_permissions(tmp_path, monkeypatch, capsys):
    calls: list[str] = []
    run = _hook_env(monkeypatch, capsys, calls)
    artifacts = tmp_path / "artifacts"
    tp = _transcript(tmp_path, ["почини++баг"])
    out = run(
        {"invocationNum": 0, "transcriptPath": tp, "artifactDirectoryPath": str(artifacts), "conversationId": "conv-perm"},
        "antigravity",
    )
    assert "Prompt Enhancer (++)" in out and len(calls) == 1

    scratch = artifacts / "scratch"
    state = scratch / ".prompt_enhancer_state.json"
    assert state.is_file()
    assert stat.S_IMODE(scratch.stat().st_mode) == 0o700
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    assert json.loads(state.read_text(encoding="utf-8"))["conv-perm"] == [pe._step_key("почини++баг")]
    assert list(scratch.iterdir()) == [state]  # атомарная запись не оставляет tmp-файлов


def test_agy_state_keeps_every_processed_key_not_only_last(tmp_path, monkeypatch, capsys):
    """Состояние хранит все обработанные ключи разговора, не только последний.

    Сценарий возврата: invocationNum 0 — `alpha++` (улучшен), invocationNum 1 —
    посреди хода `beta++` (улучшен), invocationNum 2 — 100 строк `{}` без нового
    USER_INPUT: транскрипт уже не видит `beta++`, `lastUserInput` всё ещё
    `alpha++` — повтор `alpha` молчит (`_run_pi_enhancer` вызван ровно 2 раза).
    """
    calls: list[str] = []
    run = _hook_env(monkeypatch, capsys, calls)
    base = {
        "artifactDirectoryPath": str(tmp_path / "artifacts"),
        "conversationId": "conv-allkeys",
        "cwd": str(tmp_path),
        "lastUserInput": "alpha++",
    }
    tp = tmp_path / "transcript.jsonl"

    def user_input(text: str) -> str:
        return json.dumps({"type": "USER_INPUT", "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"}) + "\n"

    tp.write_text(user_input("alpha++"), encoding="utf-8")
    run({**base, "invocationNum": 0, "transcriptPath": str(tp)}, "antigravity")
    assert len(calls) == 1 and calls[0] == "alpha"

    tp.write_text(user_input("alpha++") + user_input("beta++"), encoding="utf-8")
    run({**base, "invocationNum": 1, "transcriptPath": str(tp)}, "antigravity")
    assert len(calls) == 2 and calls[1] == "beta"

    tp.write_text(user_input("alpha++") + user_input("beta++") + "{}\n" * 100, encoding="utf-8")
    out = run({**base, "invocationNum": 2, "transcriptPath": str(tp)}, "antigravity")
    assert out == "" and len(calls) == 2


def test_agy_turn_start_prefers_fresh_last_user_input(tmp_path, monkeypatch, capsys):
    """Начало хода: свежий lastUserInput важнее отстающего транскрипта (не повторять прошлый «++»)."""
    calls: list[str] = []
    run = _hook_env(monkeypatch, capsys, calls)
    tp = _transcript(tmp_path, ["продолжай++"], name="lag.jsonl")
    base = {"transcriptPath": tp, "artifactDirectoryPath": str(tmp_path / "artifacts"), "conversationId": "conv-lag", "cwd": str(tmp_path)}
    out = run({**base, "invocationNum": 0, "lastUserInput": "остановись"}, "antigravity")
    assert out == "" and calls == []


def test_agy_same_text_new_turn_is_enhanced_again(tmp_path, monkeypatch, capsys):
    """Начало хода — новое сообщение человека: повтор того же текста («что осталось? ++») улучшается снова."""
    calls: list[str] = []
    run = _hook_env(monkeypatch, capsys, calls)
    tp = _transcript(tmp_path, ["что осталось? ++"], name="again.jsonl")
    base = {"transcriptPath": tp, "artifactDirectoryPath": str(tmp_path / "artifacts"), "conversationId": "conv-again", "cwd": str(tmp_path)}
    run({**base, "invocationNum": 0}, "antigravity")
    out = run({**base, "invocationNum": 1}, "antigravity")
    assert out == "" and len(calls) == 1
    _transcript(tmp_path, ["что осталось? ++", "что осталось? ++"], name="again.jsonl")
    out = run({**base, "invocationNum": 0}, "antigravity")
    assert "Prompt Enhancer (++)" in out and len(calls) == 2


def test_agy_old_state_string_read_as_single_key_list(tmp_path, monkeypatch, capsys):
    """Старый формат состояния (строка вместо списка) — список из одного ключа."""
    calls: list[str] = []
    run = _hook_env(monkeypatch, capsys, calls)
    artifacts = tmp_path / "artifacts"
    scratch = artifacts / "scratch"
    scratch.mkdir(parents=True, mode=0o700)
    state = scratch / ".prompt_enhancer_state.json"
    state.write_text(json.dumps({"conv-legacy": pe._step_key("alpha++")}), encoding="utf-8")

    tp = _transcript(tmp_path, ["alpha++"], name="legacy.jsonl")
    base = {"transcriptPath": tp, "artifactDirectoryPath": str(artifacts), "conversationId": "conv-legacy", "cwd": str(tmp_path)}

    # Уже обработанный ключ в старом формате — посреди хода молчит
    out = run({**base, "invocationNum": 1}, "antigravity")
    assert out == "" and len(calls) == 0

    # Новый шаг дописывается в список, старый ключ сохраняется
    _transcript(tmp_path, ["alpha++", "beta++"], name="legacy.jsonl")
    out = run({**base, "invocationNum": 2}, "antigravity")
    assert "Prompt Enhancer (++)" in out and len(calls) == 1
    assert json.loads(state.read_text(encoding="utf-8"))["conv-legacy"] == [
        pe._step_key("alpha++"),
        pe._step_key("beta++"),
    ]


def test_state_key_list_capped_at_64(tmp_path):
    """Список обработанных ключей держит последние 64: старые отбрасываются."""
    path = tmp_path / "scratch" / ".prompt_enhancer_state.json"
    old_keys = [f"sha:{i:064x}" for i in range(64)]
    pe._write_state(path, "conv", "sha:new", {"conv": old_keys})
    saved = json.loads(path.read_text(encoding="utf-8"))["conv"]
    assert len(saved) == 64
    assert saved[0] == old_keys[1]
    assert saved[-1] == "sha:new"
