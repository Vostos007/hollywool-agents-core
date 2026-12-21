"""Дедупликация тела скилла в Jev-хуке (наряд tokens-agents-1010, М3).

Ключ дедупликации — сессия + agent_id + поколение контекста (размер+mtime
транскрипта): повтор в том же контексте подавляется, другой дочерний агент и
находка после сжатия видны снова. Битый кэш, недоступный каталог, занятый
замок и отсутствие identity — прежнее поведение (вставить). BODY_MAX_CHARS
остаётся потолком тела; тело не заменяется строкой-советом.

Все сценарии на подложном _route_top и временном реестре — без живой сети.
"""
import fcntl
import hashlib
import io
import json
import sys

import pytest

from orchestration.jev import skill_route_hook


ALPHA_MD = ("---\nname: alpha\ndescription: чинит расчёт маржи\n---\n\n"
            "# alpha\n\n" + "тело скилла " * 300 + "\n")


def _skill_tree(tmp_path):
    base = tmp_path / "skills"
    d = base / "alpha"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(ALPHA_MD, encoding="utf-8")
    return str(base)


def _patch_top(monkeypatch):
    monkeypatch.setattr(skill_route_hook, "_route_top",
                        lambda *a, **k: [["alpha", 0.90]])


def _ident(session="sess-1", agent="main", generation="100:111"):
    return {"session": session, "agent_id": agent, "generation": generation}


@pytest.fixture(autouse=True)
def _dedup_home(tmp_path, monkeypatch):
    monkeypatch.setenv("JEV_DEDUP_DIR", str(tmp_path / "dedup"))
    monkeypatch.setenv("LANE_STATE_HOME", str(tmp_path / "state"))


def test_first_insert_keeps_body_and_cap(tmp_path, monkeypatch):
    """(+) первая вставка: тело с шапкой, потолок BODY_MAX_CHARS сохранён."""
    _patch_top(monkeypatch)
    text = skill_route_hook.route_hint("почини расчёт маржи",
                                       registry=_skill_tree(tmp_path), identity=_ident())
    assert text is not None and text.startswith("Jev выбрал скилл alpha")
    assert "тело скилла" in text, "тело не заменяется строкой «загрузи скилл»"
    assert len(text) <= skill_route_hook.BODY_MAX_CHARS + 200


def test_repeat_same_context_suppressed(tmp_path, monkeypatch):
    """(+) повтор находки в том же контексте — хук молчит (тело не дублируется)."""
    _patch_top(monkeypatch)
    registry = _skill_tree(tmp_path)
    assert skill_route_hook.route_hint("задача", registry=registry, identity=_ident())
    assert skill_route_hook.route_hint("задача", registry=registry, identity=_ident()) is None


def test_other_child_agent_sees_body_again(tmp_path, monkeypatch):
    """(−) другой дочерний агент (другой agent_id) не наследует подавление."""
    _patch_top(monkeypatch)
    registry = _skill_tree(tmp_path)
    assert skill_route_hook.route_hint("задача", registry=registry,
                                       identity=_ident(agent="main"))
    assert skill_route_hook.route_hint("задача", registry=registry,
                                       identity=_ident(agent="agent-9")) is not None


def test_compaction_new_generation_sees_body(tmp_path, monkeypatch):
    """(−) сжатие: поколение (размер+mtime транскрипта) сменилось — видит снова."""
    _patch_top(monkeypatch)
    registry = _skill_tree(tmp_path)
    assert skill_route_hook.route_hint("задача", registry=registry,
                                       identity=_ident(generation="5000:1"))
    assert skill_route_hook.route_hint("задача", registry=registry,
                                       identity=_ident(generation="1200:2")) is not None


def test_broken_cache_falls_back_to_insert(tmp_path, monkeypatch):
    """(−) битый кэш (не JSON) — прежнее поведение: вставить и начать заново."""
    _patch_top(monkeypatch)
    registry = _skill_tree(tmp_path)
    assert skill_route_hook.route_hint("задача", registry=registry, identity=_ident())
    for f in skill_route_hook._dedup_state_dir().glob("*.json"):
        f.write_text("это не json {{{", encoding="utf-8")
    assert skill_route_hook.route_hint("задача", registry=registry,
                                       identity=_ident()) is not None


def test_unavailable_cache_falls_back_to_insert(tmp_path, monkeypatch):
    """(−) недоступный каталог кэша — вставка без падения."""
    _patch_top(monkeypatch)
    monkeypatch.setenv("JEV_DEDUP_DIR", "/proc/definitely/not/writable")
    assert skill_route_hook.route_hint("задача", registry=_skill_tree(tmp_path),
                                       identity=_ident()) is not None


def test_busy_lock_falls_back_to_insert(tmp_path, monkeypatch):
    """(−) параллельный вызов: замок занят — вставка (худший исход — дубль)."""
    _patch_top(monkeypatch)
    registry = _skill_tree(tmp_path)
    state = skill_route_hook._dedup_state_dir()
    state.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(b"sess-1\0main\0100:111").hexdigest()
    held = open(state / f"{key}.json", "a+")
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert skill_route_hook.route_hint("задача", registry=registry,
                                           identity=_ident()) is not None
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()


@pytest.mark.parametrize("ident", [None,
                                   {"session": "s", "agent_id": "main", "generation": None},
                                   {"session": None, "agent_id": "main", "generation": "1:1"}],
                         ids=["нет-identity", "нет-поколения", "нет-сессии"])
def test_missing_identity_keeps_old_behavior(tmp_path, monkeypatch, ident):
    """(−) нет identity или поколения — прежнее поведение (вставить)."""
    _patch_top(monkeypatch)
    assert skill_route_hook.route_hint("задача", registry=_skill_tree(tmp_path),
                                       identity=ident) is not None


def test_main_builds_identity_from_payload(tmp_path, monkeypatch):
    """(+) main() собирает identity из payload Claude Code: session_id,
    agent_id, transcript_path -> поколение; повтор подавлен."""
    _patch_top(monkeypatch)
    registry = _skill_tree(tmp_path)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(skill_route_hook.subprocess, "run", lambda *a, **k: types_ok())
    payload = {"prompt": "задача", "session_id": "sess-7", "agent_id": "agent-2",
               "cwd": str(tmp_path), "transcript_path": str(transcript)}
    monkeypatch.setenv("JEV_SKILL_DIRS", registry)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert skill_route_hook.main() == 0
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert skill_route_hook.main() == 0
    rows = list(skill_route_hook._dedup_state_dir().glob("*.json"))
    assert rows, "файл кэша дедупликации создан"


def types_ok():
    import types
    return types.SimpleNamespace(
        returncode=0,
        stdout='{"top": [["alpha", 0.90]], "degraded": false, "reason": ""}',
        stderr="")


# --- поколение контекста: стабильно при добавлениях, меняется при сжатии ---

def test_generation_stable_across_ordinary_appends(tmp_path):
    """(+) обычный ход дописывает транскрипт — поколение то же, повтор подавлен."""
    transcript = tmp_path / "tr.jsonl"
    transcript.write_text('{"type":"user","message":"задача"}\n', encoding="utf-8")
    first = skill_route_hook._transcript_generation(str(transcript))
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write('{"type":"assistant","message":"работа"}\n')
        fh.write('{"type":"user","message":"ещё ход"}\n')
    assert skill_route_hook._transcript_generation(str(transcript)) == first


def test_generation_changes_on_rewrite_compaction(tmp_path):
    """(+) сжатие переписало файл (новая первая строка) — поколение новое."""
    transcript = tmp_path / "tr.jsonl"
    transcript.write_text('{"type":"user","message":"задача"}\n', encoding="utf-8")
    before = skill_route_hook._transcript_generation(str(transcript))
    transcript.write_text(
        '{"type":"user","isCompactSummary":true,"message":"саммари"}\n',
        encoding="utf-8")
    assert skill_route_hook._transcript_generation(str(transcript)) != before


def test_generation_changes_on_appended_summary(tmp_path):
    """(+) сжатие дописало компакт-саммари (первая строка та же) — поколение новое."""
    transcript = tmp_path / "tr.jsonl"
    transcript.write_text('{"type":"user","message":"задача"}\n', encoding="utf-8")
    before = skill_route_hook._transcript_generation(str(transcript))
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write('{"type":"user","isCompactSummary":true,"message":"саммари"}\n')
    assert skill_route_hook._transcript_generation(str(transcript)) != before


def test_generation_missing_file_is_none(tmp_path):
    """(−) нет файла — None: дедупликация отключается, тело вставляется."""
    assert skill_route_hook._transcript_generation(str(tmp_path / "нет")) is None
    assert skill_route_hook._transcript_generation(None) is None
