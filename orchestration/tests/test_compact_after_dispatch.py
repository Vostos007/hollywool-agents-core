"""Хук «сначала раздать, потом сжиматься» (hooks/compact_after_dispatch.py).

PreCompact(auto): нераспределённая работа в ходе — block (до трёх отсрочек
за цикл); фоновый Agent без уведомления, раздача в ходе (Agent/SendMessage/
Workflow, Bash с hw-run task), полный контекст, отсутствие usage, ручное
сжатие, субагент и любой сбой хука — сжатие разрешено. PostToolUse: одно
напоминание после отсрочки, сброс цикла после раздачи. Секрет из транскрипта
наружу не выходит; session_id с ../ не выводит файл состояния из каталога.
register_hook ставит PreCompact и PostToolUse и снимает их --restore-ом.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "hooks" / "compact_after_dispatch.py"

# Строка-приманка для проверки «секрет из транскрипта не выходит наружу».
# Собрана по частям: в репозитории не должно быть литералом даже фальшивого
# секрета (гейт no_secrets).
FAKE_SECRET = "GH_" + "TOKEN=gh" + "p_" + "FAKE" * 8 + "12"

REMINDER = ("Сжатие отложено: сначала раздай шаги исполнителям (Agent / hw-run), "
            "потом сжатие пройдёт само.")
BLOCK_REASON = "сначала раздай шаги исполнителям, потом сжатие"

# usage заметно ниже потолка по умолчанию (400000 + 200000 = 600000).
LOW_USAGE = {"input_tokens": 90000, "cache_read_input_tokens": 5000,
             "cache_creation_input_tokens": 5000}


def run_hook(payload, env, raw=None):
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input=raw if raw is not None else json.dumps(payload),
        capture_output=True, text=True, env=env, timeout=30)
    assert "Traceback" not in result.stderr, result.stderr[-300:]
    return result


def make_env(root, window=None):
    """Временный HOME (settings.json с autoCompactWindow) и каталог состояния."""
    home = root / "home"
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    if window is not None:
        (home / ".claude" / "settings.json").write_text(
            json.dumps({"autoCompactWindow": window}), encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k not in {"HW_COMPACT_STATE_DIR", "HW_ROLE", "HW_BUDGET_STATE_DIR"}}
    env["HOME"] = str(home)
    env["HW_COMPACT_STATE_DIR"] = str(root / "state")
    return env


def write_transcript(path, records):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
                    encoding="utf-8")
    return path


def human(text, uuid):
    return {"type": "user", "uuid": uuid, "message": {"role": "user", "content": text}}


def assistant(text, uuid, usage=LOW_USAGE):
    msg = {"role": "assistant", "content": [{"type": "text", "text": text}]}
    if usage is not None:
        msg["usage"] = dict(usage)
    return {"type": "assistant", "uuid": uuid, "message": msg}


def assistant_tools(blocks, uuid, usage=LOW_USAGE):
    msg = {"role": "assistant", "content": list(blocks)}
    if usage is not None:
        msg["usage"] = dict(usage)
    return {"type": "assistant", "uuid": uuid, "message": msg}


def tool_use(name, id_, input_):
    return {"type": "tool_use", "id": id_, "name": name, "input": input_}


def tool_result(id_):
    """Ответ инструмента — user-запись, человеком не считается."""
    return {"type": "user",
            "message": {"role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": id_,
                                     "content": "ok"}]}}


def blocks_human(blocks, uuid):
    """Сообщение человека с нетекстовыми блоками (изображение, документ)."""
    return {"type": "user", "uuid": uuid,
            "message": {"role": "user", "content": list(blocks)}}


def notification(id_, uuid):
    """Уведомление о завершении фоновой задачи — user-запись с task-notification."""
    text = (f"<task-notification>фоновой агент завершился</task-notification>\n"
            f"<tool-use-id>{id_}</tool-use-id>")
    return {"type": "user", "uuid": uuid,
            "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


def boundary(uuid):
    return {"type": "system", "subtype": "compact_boundary", "uuid": uuid}


def undistributed_transcript(tmp_path):
    """Человек написал, ассистент только читал — работа не роздана."""
    return write_transcript(tmp_path / "undistributed.jsonl", [
        human("сделай отчёт по продажам", "h1"),
        assistant("смотрю данные", "a1"),
        assistant_tools([tool_use("Read", "toolu_r1", {"file_path": "x.csv"})], "a2"),
        tool_result("toolu_r1"),
    ])


def pre_compact(transcript, session="s1", trigger="auto", **extra):
    payload = {"hook_event_name": "PreCompact", "session_id": session,
               "trigger": trigger, "transcript_path": str(transcript)}
    payload.update(extra)
    return payload


def post_tool_use(tool, session="s1", **input_):
    return {"hook_event_name": "PostToolUse", "session_id": session,
            "tool_name": tool, "tool_input": dict(input_)}


def test_undistributed_blocks_then_one_reminder(tmp_path):
    """(+) нераспределённая работа + auto: block; PostToolUse(Read) — ровно одно
    напоминание; повторный PostToolUse — пусто. Секрет из транскрипта не выходит."""
    env = make_env(tmp_path)
    tr = write_transcript(tmp_path / "t.jsonl", [
        human(f"проверь утечки, вот ключ {FAKE_SECRET}", "h1"),
        assistant("читаю историю", "a1"),
        assistant_tools([tool_use("Bash", "toolu_b1", {"command": "cat notes.txt"})], "a2"),
        tool_result("toolu_b1"),
    ])
    r1 = run_hook(pre_compact(tr), env)
    assert json.loads(r1.stdout) == {"decision": "block", "reason": BLOCK_REASON}
    r2 = run_hook(post_tool_use("Read", file_path="x"), env)
    out = json.loads(r2.stdout)
    spec = out["hookSpecificOutput"]
    assert spec["hookEventName"] == "PostToolUse"
    assert spec["additionalContext"] == REMINDER
    r3 = run_hook(post_tool_use("Read", file_path="x"), env)
    assert r3.stdout == ""
    for res in (r1, r2, r3):
        assert FAKE_SECRET not in res.stdout
        assert FAKE_SECRET not in res.stderr


def test_background_agent_running_allows_until_notified(tmp_path):
    """(+/−) фоновый Agent без уведомления — сжатие разрешено; после уведомления
    и нового сообщения человека без раздачи — снова block."""
    env = make_env(tmp_path)
    bg_input = {"prompt": "build", "run_in_background": True}
    running = write_transcript(tmp_path / "running.jsonl", [
        human("запусти сборку", "h1"),
        assistant_tools([tool_use("Agent", "toolu_bg1", bg_input)], "a1"),
    ])
    assert run_hook(pre_compact(running), env).stdout == ""
    notified = write_transcript(tmp_path / "notified.jsonl", [
        human("запусти сборку", "h1"),
        assistant_tools([tool_use("Agent", "toolu_bg1", bg_input)], "a1"),
        notification("toolu_bg1", "n1"),
        human("ну что там?", "h2"),
    ])
    r = run_hook(pre_compact(notified), env)
    assert json.loads(r.stdout)["decision"] == "block"


def test_dispatch_in_turn_allows(tmp_path):
    """(−) раздача в текущем ходе (Agent, Bash с hw-run task) — сжатие разрешено."""
    env = make_env(tmp_path)
    agent = write_transcript(tmp_path / "agent.jsonl", [
        human("разбери дефект", "h1"),
        assistant_tools([tool_use("Agent", "toolu_a1", {"prompt": "fix"})], "a1"),
    ])
    assert run_hook(pre_compact(agent), env).stdout == ""
    hwrun = write_transcript(tmp_path / "hwrun.jsonl", [
        human("разбери дефект", "h1"),
        assistant_tools([tool_use("Bash", "toolu_b1", {"command":
                     "hw-run task --agent check --task-mode implementation"})], "a1"),
    ])
    assert run_hook(pre_compact(hwrun), env).stdout == ""


def test_image_only_human_message_moves_anchor(tmp_path):
    """(+) старая задача роздана Agent, человек прислал только изображение,
    раздачи нет: ход считается от изображения — block, а не разрешение."""
    env = make_env(tmp_path)
    image = [{"type": "image",
              "source": {"type": "base64", "media_type": "image/png",
                         "data": "iVBORw0KGgo="}}]
    tr = write_transcript(tmp_path / "image_turn.jsonl", [
        human("сделай отчёт", "h0"),
        assistant_tools([tool_use("Agent", "toolu_a1", {"prompt": "fix"})], "a0"),
        blocks_human(image, "h1"),
    ])
    r = run_hook(pre_compact(tr), env)
    assert json.loads(r.stdout)["decision"] == "block"


def test_tool_result_only_user_record_is_not_human(tmp_path):
    """(−) user-запись только из tool_result — не человек: якорь остаётся на
    сообщении с раздачей, сжатие разрешено."""
    env = make_env(tmp_path)
    tr = write_transcript(tmp_path / "tool_result_tail.jsonl", [
        human("почини сборку", "h1"),
        assistant_tools([tool_use("Agent", "toolu_a1", {"prompt": "fix"})], "a1"),
        tool_result("toolu_a1"),
    ])
    assert run_hook(pre_compact(tr), env).stdout == ""


def test_document_only_user_record_is_human(tmp_path):
    """(+) документ без текста — человек: новая задача без раздачи — block."""
    env = make_env(tmp_path)
    document = [{"type": "document",
                 "source": {"type": "base64", "media_type": "application/pdf",
                            "data": "JVBERi0="}}]
    tr = write_transcript(tmp_path / "doc_turn.jsonl", [
        human("сделай отчёт", "h0"),
        assistant_tools([tool_use("Agent", "toolu_a1", {"prompt": "fix"})], "a0"),
        blocks_human(document, "h1"),
    ])
    r = run_hook(pre_compact(tr), env)
    assert json.loads(r.stdout)["decision"] == "block"


def test_three_deferrals_then_allow_and_reset_by_dispatch(tmp_path):
    """(+) 3 отсрочки за цикл: 4-я попытка разрешена; PostToolUse(Agent)
    обнуляет счётчик — следующая попытка снова отсрочка."""
    env = make_env(tmp_path)
    tr = undistributed_transcript(tmp_path)
    outs = [run_hook(pre_compact(tr), env).stdout for _ in range(4)]
    assert [json.loads(o)["decision"] for o in outs[:3]] == ["block"] * 3
    assert outs[3] == ""
    assert run_hook(post_tool_use("Agent", prompt="fix"), env).stdout == ""
    assert json.loads(run_hook(pre_compact(tr), env).stdout)["decision"] == "block"


def test_full_context_or_missing_usage_allows(tmp_path):
    """(−) usage заметно ниже потолка — block; на потолке (400000+200000)
    — разрешить; usage нет — разрешить; потолок ограничен 850000."""
    env = make_env(tmp_path, window=400000)
    low = write_transcript(tmp_path / "low.jsonl", [
        human("задача", "h1"),
        assistant("работаю", "a1", usage={"input_tokens": 500000,
                                          "cache_read_input_tokens": 10000,
                                          "cache_creation_input_tokens": 10000}),
    ])
    assert json.loads(run_hook(pre_compact(low), env).stdout)["decision"] == "block"
    full = write_transcript(tmp_path / "full.jsonl", [
        human("задача", "h1"),
        assistant("работаю", "a1", usage={"input_tokens": 500000,
                                          "cache_read_input_tokens": 50000,
                                          "cache_creation_input_tokens": 50000}),
    ])
    assert run_hook(pre_compact(full), env).stdout == ""
    no_usage = write_transcript(tmp_path / "none.jsonl", [
        human("задача", "h1"), assistant("работаю", "a1", usage=None),
    ])
    assert run_hook(pre_compact(no_usage), env).stdout == ""
    env_cap = make_env(tmp_path / "cap", window=1000000)  # потолок min(1.2M, 850000)
    capped = write_transcript(tmp_path / "capped.jsonl", [
        human("задача", "h1"),
        assistant("работаю", "a1", usage={"input_tokens": 700000,
                                          "cache_read_input_tokens": 130000,
                                          "cache_creation_input_tokens": 10000}),
    ])
    assert json.loads(run_hook(pre_compact(capped, session="s2"), env_cap).stdout)["decision"] == "block"
    at_cap = write_transcript(tmp_path / "at_cap.jsonl", [
        human("задача", "h1"),
        assistant("работаю", "a1", usage={"input_tokens": 700000,
                                          "cache_read_input_tokens": 140000,
                                          "cache_creation_input_tokens": 10000}),
    ])
    assert run_hook(pre_compact(at_cap, session="s3"), env_cap).stdout == ""


def test_unknown_usage_shapes_allow(tmp_path):
    """(−) usage {} и usage с одним нечисловым полем — usage неизвестен, сжатие
    разрешено; контрольный числовой usage заметно ниже потолка — block."""
    env = make_env(tmp_path)
    empty = write_transcript(tmp_path / "usage_empty.jsonl", [
        human("задача", "h1"), assistant("работаю", "a1", usage={}),
    ])
    assert run_hook(pre_compact(empty, session="u_empty"), env).stdout == ""
    stringy = write_transcript(tmp_path / "usage_string.jsonl", [
        human("задача", "h2"),
        assistant("работаю", "a2", usage={"input_tokens": "500000"}),
    ])
    assert run_hook(pre_compact(stringy, session="u_str"), env).stdout == ""
    control = write_transcript(tmp_path / "usage_valid.jsonl", [
        human("задача", "h3"),
        assistant("работаю", "a3", usage={"input_tokens": 500000,
                                          "cache_read_input_tokens": 10000,
                                          "cache_creation_input_tokens": 10000}),
    ])
    r = run_hook(pre_compact(control, session="u_valid"), env)
    assert json.loads(r.stdout)["decision"] == "block"


def test_manual_trigger_and_subagent_allow(tmp_path):
    """(−) trigger=manual и субагент (agent_id/agentId) — сжатие не откладывается."""
    env = make_env(tmp_path)
    tr = undistributed_transcript(tmp_path)
    assert run_hook(pre_compact(tr, trigger="manual"), env).stdout == ""
    assert run_hook(pre_compact(tr, agent_id="agent-9"), env).stdout == ""
    assert run_hook(pre_compact(tr, agentId="agent-9"), env).stdout == ""


def test_boundary_restarts_turn(tmp_path):
    """(+) после compact_boundary настоящего человека нет — ход считается от
    границы: нераспределённая возня — block; раздача после границы — разрешить."""
    env = make_env(tmp_path)
    after_boundary = write_transcript(tmp_path / "after_boundary.jsonl", [
        human("старая задача", "h0"),
        assistant("готово", "a0"),
        boundary("b1"),
        assistant("продолжаю", "a1"),
        assistant_tools([tool_use("Grep", "toolu_g1", {"pattern": "x"})], "a2"),
        tool_result("toolu_g1"),
    ])
    assert json.loads(run_hook(pre_compact(after_boundary), env).stdout)["decision"] == "block"
    dispatched = write_transcript(tmp_path / "dispatched.jsonl", [
        human("старая задача", "h0"),
        assistant("готово", "a0"),
        boundary("b1"),
        assistant_tools([tool_use("SendMessage", "toolu_m1", {"message": "делай"})], "a1"),
    ])
    assert run_hook(pre_compact(dispatched), env).stdout == ""


def test_broken_inputs_fail_open(tmp_path):
    """(−) пустой stdin, мусор вместо JSON, нет файла транскрипта, каталог
    состояния — висячий симлинк: rc 0, пусто, без Traceback."""
    env = make_env(tmp_path)
    for raw in ("", "{это не json"):
        r = run_hook({}, env, raw=raw)
        assert r.returncode == 0 and r.stdout == ""
    assert run_hook(pre_compact(tmp_path / "nope.jsonl"), env).stdout == ""
    link = tmp_path / "state-link"
    link.symlink_to(tmp_path / "nowhere")
    env_link = dict(env, HW_COMPACT_STATE_DIR=str(link))
    tr = undistributed_transcript(tmp_path)
    r = run_hook(pre_compact(tr), env_link)
    assert r.returncode == 0 and r.stdout == ""


def test_session_path_traversal_stays_in_state_dir(tmp_path):
    """(−) session_id с ../ не выводит файл состояния из каталога."""
    env = make_env(tmp_path)
    tr = undistributed_transcript(tmp_path)
    r = run_hook(pre_compact(tr, session="../../outside"), env)
    assert json.loads(r.stdout)["decision"] == "block"
    state = tmp_path / "state"
    saved = json.loads((state / "outside.json").read_text(encoding="utf-8"))
    assert saved["deferrals"] == 1
    assert not (tmp_path / "outside.json").exists()
    assert not (state.parent / "outside.json").exists() or (state / "outside.json").is_file()


def test_state_dir_symlink_to_existing_dir_fails_open(tmp_path):
    """(−) каталог состояния — симлинк на СУЩЕСТВУЮЩИЙ каталог: сжатие
    разрешено, в цели ничего не создано, права цели не изменены."""
    env = make_env(tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    os.chmod(target, 0o755)
    link = tmp_path / "state-link"
    link.symlink_to(target)
    env_link = dict(env, HW_COMPACT_STATE_DIR=str(link))
    tr = undistributed_transcript(tmp_path)
    r = run_hook(pre_compact(tr), env_link)
    assert r.returncode == 0 and r.stdout == ""
    assert [p.name for p in sorted(target.iterdir())] == []
    assert target.stat().st_mode & 0o777 == 0o755


def test_corrupt_state_file_fails_open(tmp_path):
    """(−) битый JSON в файле состояния: сжатие разрешено, файл не переписан."""
    env = make_env(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    os.chmod(state, 0o700)
    saved = state / "s1.json"
    saved.write_text("{битый json", encoding="utf-8")
    tr = undistributed_transcript(tmp_path)
    r = run_hook(pre_compact(tr), env)
    assert r.returncode == 0 and r.stdout == ""
    assert saved.read_text(encoding="utf-8") == "{битый json"


@pytest.mark.skipif(os.geteuid() == 0, reason="под root права на чтение не действуют")
def test_unreadable_state_file_fails_open(tmp_path):
    """(−) файл состояния без прав чтения (000): сжатие разрешено, файл не тронут."""
    env = make_env(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    os.chmod(state, 0o700)
    saved = state / "s1.json"
    saved.write_text(json.dumps({"cycle": "x", "deferrals": 1}), encoding="utf-8")
    os.chmod(saved, 0o000)
    tr = undistributed_transcript(tmp_path)
    r = run_hook(pre_compact(tr), env)
    os.chmod(saved, 0o600)
    assert r.returncode == 0 and r.stdout == ""
    assert json.loads(saved.read_text(encoding="utf-8")) == {"cycle": "x", "deferrals": 1}


def test_register_hook_installs_and_restores_compact_entries(tmp_path):
    """(+) register_hook: PreCompact (timeout 10, без matcher) и PostToolUse
    (matcher *, timeout 5) с путём хука; повтор идемпотентен; restore снимает."""
    sys.path.insert(0, str(REPO / "install"))
    import register_hook as rh

    rep = rh.merge(tmp_path)
    assert rep["ok"] is True
    data = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    pre_groups = [g for g in data["hooks"]["PreCompact"] if isinstance(g, dict)]
    pre_hits = [h for g in pre_groups for h in g.get("hooks", [])
                if "compact_after_dispatch.py" in h.get("command", "")]
    assert len(pre_hits) == 1 and pre_hits[0]["timeout"] == 10
    assert all(not g.get("matcher") for g in pre_groups), "PreCompact без matcher"
    post_groups = [g for g in data["hooks"].get("PostToolUse", [])
                   if isinstance(g, dict) and g.get("matcher") == "*"]
    post_hits = [h for g in post_groups for h in g.get("hooks", [])
                 if "compact_after_dispatch.py" in h.get("command", "")]
    assert len(post_hits) == 1 and post_hits[0]["timeout"] == 5

    rep2 = rh.merge(tmp_path)
    assert rep2["ok"] is True and rep2["already"] is True and rep2["backup"] is None

    rh.restore(tmp_path)
    hooks2 = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    hooks2 = hooks2.get("hooks", {})
    assert "PreCompact" not in hooks2 and "PostToolUse" not in hooks2
