"""Гейт вопроса владельцу: resolve, советник, журнал, хук end-to-end (enh-aa3198)."""
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))

import owner_question as oq  # noqa: E402

HOOK = REPO / "hooks" / "owner_question_gate.py"
NIGHT = "2026-11-23T23:00:00"
DAY = "2026-11-23T12:00:00"

BASIS_TEXT = "Принципы владельца: не терять деньги клиентов, выкат только после зелёного полного набора.\n"


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _sync_hook_journal(monkeypatch):
    """Хук в процессе теста пишет журнал синхронно (без fork внутри pytest)."""
    monkeypatch.setenv("HW_HOOK_TEST", "1")
    monkeypatch.setenv("HW_HOOK_SYNC_JOURNAL", "1")


def _q(question="Какой подход?", header="Подход", options=None):
    return {
        "question": question,
        "header": header,
        "multiSelect": False,
        "options": options if options is not None else [
            {"label": "A (Recommended)", "description": "x"},
            {"label": "B", "description": "y"},
        ],
    }


def _payload(questions, tool_name="AskUserQuestion"):
    return {"tool_name": tool_name, "session_id": "t1", "tool_input": {"questions": questions}}


def _run(tmp_path, payload, now=NIGHT, basis=BASIS_TEXT, extra_env=None):
    """Запуск живого хука: изолированные HW_DECISIONS_DIR и HW_OWNER_BASIS;
    подмена часов HW_NOW работает только с HW_HOOK_TEST=1."""
    dec = tmp_path / "dec"
    basis_file = tmp_path / "owner-basis.md"
    if basis is not None:
        basis_file.write_text(basis, encoding="utf-8")
    env = {**os.environ,
           "HW_HOOK_TEST": "1",
           "HW_NOW": now,
           "HW_DECISIONS_DIR": str(dec),
           "HW_OWNER_BASIS": str(basis_file)}
    env.update(extra_env or {})
    env.update(extra_env or {})
    r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                       capture_output=True, text=True, timeout=30, env=env)
    return r, dec, basis_file


def _journal(dec):
    files = sorted(dec.glob("*.jsonl"))
    if not files:
        return None, []
    lines = files[0].read_text(encoding="utf-8").splitlines()
    return files[0], [json.loads(line) for line in lines]


def test_agy_invalid_json_is_denied_even_in_daytime(tmp_path):
    env = {**os.environ, 'HW_HOOK_FORMAT': 'antigravity', 'HW_HOOK_TEST': '1', 'HW_NOW': DAY}
    r = subprocess.run([sys.executable, str(HOOK)], input='{', capture_output=True, text=True, env=env)
    assert r.returncode == 0
    assert json.loads(r.stdout)['decision'] == 'deny'


@pytest.mark.parametrize('shape,agent', [('agy', 'astra-pi'), ('codex', 'agy-argon')])
def test_non_claude_advisor_hint_is_real_route(tmp_path, shape, agent):
    payload = ({'toolCall': {'name': 'ask_question', 'args': {'questions': [_q()]}}}
               if shape == 'agy' else _payload([_q()], 'request_user_input'))
    r, _, _ = _run(tmp_path, payload, DAY)
    reason = (json.loads(r.stdout)['reason'] if shape == 'agy'
              else json.loads(r.stdout)['hookSpecificOutput']['permissionDecisionReason'])
    assert f'hw-run task --agent {agent} --task-mode review -- "<вопрос>"' in reason


# --- resolve: матрица ночь/день, исключение/доска/обычный -----------------------


def test_resolve_night_plain_defers_to_advisor():
    out = oq.resolve([_q()], datetime(2026, 11, 23, 23, 0))
    assert out["action"] == "deny" and out["source"] == "night_advisor"
    for piece in ("advisor (fable)", "codex:codex-rescue", "gpt-6.3-astra", "A (Recommended)"):
        assert piece in out["reason"], piece


def test_resolve_day_plain_also_advisor():
    out = oq.resolve([_q()], datetime(2026, 11, 23, 12, 0))
    assert out["action"] == "deny" and out["source"] == "advisor"
    assert "advisor (fable)" in out["reason"] and "A (Recommended)" in out["reason"]


def test_resolve_night_marked_deferred_to_morning():
    out = oq.resolve([_q(question="Владелец: выкатить в прод сейчас?")], datetime(2026, 11, 23, 23, 0))
    assert out["action"] == "deny" and out["source"] == "night_deferred"
    assert "до утра" in out["reason"] and "продолжай другую работу" in out["reason"]


def test_resolve_night_live_topic_without_marker_advisor():
    out = oq.resolve([_q(question="Выкатить в прод?")], datetime(2026, 11, 23, 23, 0))
    assert out["action"] == "deny" and out["source"] == "night_advisor"


def test_resolve_day_marked_allows_owner_question():
    out = oq.resolve([_q(question="Владелец: новая оплата сервиса?")], datetime(2026, 11, 23, 12, 0))
    assert out["action"] == "allow" and out["source"] == "owner_marked"


def test_resolve_day_live_topic_without_marker_denies():
    out = oq.resolve([_q(question="Выкатить в прод?")], datetime(2026, 11, 23, 12, 0))
    assert out["action"] == "deny" and out["source"] == "advisor"
    assert "Владелец:" in out["reason"]  # подсказка объясняет маркер


def test_resolve_day_marker_in_header_counts():
    out = oq.resolve([_q(header="Владелец: доступ подрядчику")], datetime(2026, 11, 23, 12, 0))
    assert out["action"] == "allow" and out["source"] == "owner_marked"


def test_resolve_board_menu_day_allow_night_deferred():
    board = [_q(question="Ждать ответ?", header="Доска решений",
                options=[{"label": "Ответил на доске", "description": ""},
                         {"label": "Отвечу позже", "description": ""}])]
    day = oq.resolve(board, datetime(2026, 11, 23, 12, 0))
    assert day["action"] == "allow" and day["source"] == "board_wait"
    night = oq.resolve(board, datetime(2026, 11, 23, 23, 0))
    assert night["action"] == "deny" and night["source"] == "night_deferred"


def test_resolve_recommended_map_and_labels():
    out = oq.resolve([_q()], datetime(2026, 11, 23, 12, 0))
    assert out["recommended"] == {"Какой подход?": "A (Recommended)"}


# --- recommended / доска / маркер -----------------------------------------------


def test_recommended_marks():
    assert oq.recommended(_q(options=[{"label": "B"}, {"label": "A (Recommended)"}])) == ("A (Recommended)", True)
    assert oq.recommended(_q(options=[{"label": "B"}, {"label": "A (Рекомендуется)"}])) == ("A (Рекомендуется)", True)
    assert oq.recommended(_q(options=[{"label": "B"}, {"label": "A"}])) == ("B", False)
    assert oq.recommended(_q(options=[])) == ("", False)


def test_has_owner_marker():
    assert oq.has_owner_marker("Владелец: новая оплата сервиса?") is True
    assert oq.has_owner_marker("владелец: вопрос") is True
    assert oq.has_owner_marker("  **Владелец:** вопрос") is True
    assert oq.has_owner_marker("Владельцам: вопрос") is False
    assert oq.has_owner_marker("вопрос от владельца: как быть?") is False
    assert oq.owner_marked(_q(header="ВЛАДЕЛЕЦ: доступ")) is True
    assert oq.owner_marked(_q(question="просто текст")) is False


BOARD_OPTS = [{"label": "Ответил на доске", "description": ""},
              {"label": "Отвечу позже (Recommended)", "description": ""}]


def test_is_board_menu_exact_canon_labels_only():
    # меню доски — только пара меток из decision-boards.md (возврат 4 Codex:
    # подстрока «board» в «Keyboard» пропускала обычное меню днём)
    assert oq.is_board_menu([_q(options=BOARD_OPTS)]) is True
    assert oq.is_board_menu([_q(header="Keyboard", question="Replace the keyboard?",
                                options=[{"label": "Yes"}, {"label": "No"}])]) is False
    assert oq.is_board_menu([_q(header="Доска решений")]) is False
    assert oq.is_board_menu([_q(options=[{"label": "Отвечу позже", "description": ""}])]) is False
    assert oq.is_board_menu([_q(options=BOARD_OPTS + [{"label": "Другое"}])]) is False
    assert oq.is_board_menu([_q(options=[{"label": "Ответил на доске, но ещё"},
                                         {"label": "Отвечу позже"}])]) is False
    assert oq.is_board_menu([_q()]) is False


# --- базис владельца и журнал ----------------------------------------------------


def test_load_basis_missing_file_is_empty(monkeypatch):
    monkeypatch.setenv("HW_OWNER_BASIS", str(Path("нет") / "такого" / "файла.md"))
    assert oq.load_basis() == ""


def test_load_basis_truncates_to_8000(monkeypatch, tmp_path):
    f = tmp_path / "basis.md"
    f.write_text("х" * 9000, encoding="utf-8")
    monkeypatch.setenv("HW_OWNER_BASIS", str(f))
    assert len(oq.load_basis()) == 8000


def test_basis_sha_is_twelve_chars(monkeypatch, tmp_path):
    f = tmp_path / "basis.md"
    f.write_text(BASIS_TEXT, encoding="utf-8")
    monkeypatch.setenv("HW_OWNER_BASIS", str(f))
    assert oq.basis_sha() == hashlib.sha256(BASIS_TEXT.encode()).hexdigest()[:12]


def test_journal_perms_and_append(tmp_path, monkeypatch):
    monkeypatch.setenv("HW_DECISIONS_DIR", str(tmp_path / "dec"))
    now = datetime(2026, 11, 23, 23, 0)
    entry = {"time": now.isoformat(), "session_id": "t", "question": "в",
             "options": ["A"], "choice": "A", "explicit": True,
             "source": "night_advisor", "reason": "r", "basis_sha": "0" * 12}
    path = oq.journal(entry)
    assert path is not None and path.exists()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    oq.journal({**entry, "choice": "B"})
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_journal_dir_symlink_not_followed(tmp_path, monkeypatch):
    # каталог-симлинк: запись не идёт в цель симлинка (возврат 1 Codex)
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "dec"
    link.symlink_to(real)
    monkeypatch.setenv("HW_DECISIONS_DIR", str(link))
    assert oq.journal({"time": datetime(2026, 11, 23, 23, 0).isoformat(), "kind": "t"}) is None
    assert list(real.glob("*.jsonl")) == [] and list(link.glob("*.jsonl")) == []


def test_journal_file_symlink_not_followed(tmp_path, monkeypatch):
    # файл-симлинк: O_NOFOLLOW, запись не идёт в цель симлинка
    dec = tmp_path / "dec"
    dec.mkdir()
    target = tmp_path / "target.jsonl"
    target.write_text("", encoding="utf-8")
    day = datetime(2026, 11, 23, 23, 0)
    (dec / "2026-11-23.jsonl").symlink_to(target)
    monkeypatch.setenv("HW_DECISIONS_DIR", str(dec))
    assert oq.journal({"time": day.isoformat(), "kind": "t"}) is None
    assert target.read_text(encoding="utf-8") == ""


def test_journal_dir_of_foreign_owner_skipped(tmp_path, monkeypatch):
    # чужой каталог (uid не наш): запись не идёт
    dec = tmp_path / "dec"
    dec.mkdir()
    monkeypatch.setenv("HW_DECISIONS_DIR", str(dec))
    uid = oq.os.stat(dec).st_uid
    monkeypatch.setattr(oq.os, "getuid", lambda: uid + 1)
    assert oq.journal({"time": datetime(2026, 11, 23, 23, 0).isoformat(), "kind": "t"}) is None
    assert list(dec.glob("*.jsonl")) == []


def test_journal_dir_wider_than_0700_is_narrowed(tmp_path, monkeypatch):
    # возврат 2 Codex: каталог 0777 нашего uid — после записи режим 0700
    dec = tmp_path / "dec"
    dec.mkdir()
    dec.chmod(0o777)
    monkeypatch.setenv("HW_DECISIONS_DIR", str(dec))
    assert oq.journal({"time": datetime(2026, 11, 23, 23, 0).isoformat(), "kind": "t"}) is not None
    assert dec.stat().st_mode & 0o777 == 0o700


def test_journal_converts_menu_text_keys(monkeypatch, tmp_path):
    # возврат 2 Codex: journal() сам переводит header/options/choice в sha256 и длину
    monkeypatch.setenv("HW_DECISIONS_DIR", str(tmp_path / "dec"))
    entry = {"time": datetime(2026, 11, 23, 23, 0).isoformat(), "kind": "menu_question",
             "header": "Демо", "options": ["Вариант A", "Вариант B"], "choice": "Вариант A"}
    path = oq.journal(entry)
    line = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    dumped = json.dumps(line)
    assert "Демо" not in dumped and "Вариант" not in dumped
    assert "header" not in line and "options" not in line and "choice" not in line
    assert line["header_sha256"] == hashlib.sha256("Демо".encode()).hexdigest()
    assert line["header_len"] == len("Демо")
    assert line["options_sha256"] == hashlib.sha256("Вариант A\nВариант B".encode()).hexdigest()
    assert line["options_len"] == len("Вариант A\nВариант B") and line["options_count"] == 2
    assert line["choice_sha256"] == hashlib.sha256("Вариант A".encode()).hexdigest()
    assert line["choice_len"] == len("Вариант A")


def test_journal_drops_forbidden_keys_and_bad_time_is_none(monkeypatch, tmp_path):
    # одно правило для всех записей: ключи session_id/пути/сырой текст journal()
    # сбрасывает; битое время — None, не исключение (сбой записи не наружу)
    monkeypatch.setenv("HW_DECISIONS_DIR", str(tmp_path / "dec"))
    entry = {"time": datetime(2026, 11, 23, 23, 0).isoformat(), "kind": "t",
             "session_id": "s1", "plan_file": "/x/plan.md", "plan": "секретный план",
             "question": "текст вопроса"}
    path = oq.journal(entry)
    assert path is not None
    line = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    for key in ("session_id", "plan_file", "plan", "question"):
        assert key not in line, key
    assert oq.journal({"time": "не время", "kind": "t"}) is None


# --- хук end-to-end --------------------------------------------------------------


def test_hook_night_denies_and_journals_recommended(tmp_path):
    r, dec, _ = _run(tmp_path, _payload([_q()]))
    assert r.returncode == 0
    out = json.loads(r.stdout)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "A (Recommended)" in reason
    path, entries = _journal(dec)
    assert path is not None and str(path) in reason  # путь журнала в подсказке агенту
    assert path is not None and len(entries) == 1
    entry = entries[0]
    assert entry["source"] == "night_advisor"
    assert "session_id" not in entry  # журнал без session_id (возврат 1 Codex)
    dumped = json.dumps(entries)
    # возврат 2 Codex: весь текст меню — только sha256 и длина (вопрос,
    # заголовок, метки, выбранный вариант), исходных строк в журнале нет
    assert entry["question_sha256"] == hashlib.sha256("Какой подход?".encode()).hexdigest()
    assert entry["question_len"] == len("Какой подход?")
    assert entry["header_sha256"] == hashlib.sha256("Подход".encode()).hexdigest()
    assert entry["header_len"] == len("Подход")
    assert entry["choice_sha256"] == hashlib.sha256("A (Recommended)".encode()).hexdigest()
    assert entry["choice_len"] == len("A (Recommended)")
    assert entry["options_count"] == 2
    for key in ("header", "options", "choice"):
        assert key not in entry, key
    for raw in ("Какой подход?", "Подход", "A (Recommended)"):
        assert raw not in dumped, raw
    assert entry["basis_sha"] == hashlib.sha256(BASIS_TEXT.encode()).hexdigest()[:12]
    assert path.stat().st_mode & 0o777 == 0o600


def test_hook_journal_menu_text_hashed_demo(tmp_path):
    """Тест возврата 2 Codex: заголовок «Демо» и метка «Вариант A» в строке
    журнала отсутствуют — только sha256 и длина."""
    menu = _q(header="Демо", options=[{"label": "Вариант A (Recommended)", "description": ""},
                                      {"label": "Вариант B", "description": ""}])
    r, dec, _ = _run(tmp_path, _payload([menu]))
    assert r.returncode == 0
    _, entries = _journal(dec)
    dumped = json.dumps(entries)
    assert "Демо" not in dumped and "Вариант A" not in dumped
    e = entries[0]
    assert e["header_sha256"] == hashlib.sha256("Демо".encode()).hexdigest()
    assert e["choice_sha256"] == hashlib.sha256("Вариант A (Recommended)".encode()).hexdigest()


def test_hook_night_marked_denies_until_morning(tmp_path):
    r, dec, _ = _run(tmp_path, _payload([_q(question="Владелец: выкатить в прод сейчас?")]))
    out = json.loads(r.stdout)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "до утра" in out["hookSpecificOutput"]["permissionDecisionReason"]
    _, entries = _journal(dec)
    assert entries[0]["source"] == "night_deferred"


def test_hook_day_marked_passes_and_journals(tmp_path):
    r, dec, _ = _run(tmp_path, _payload([_q(question="Владелец: новая оплата сервиса?")]), now=DAY)
    assert r.returncode == 0 and r.stdout == ""
    _, entries = _journal(dec)
    assert len(entries) == 1 and entries[0]["source"] == "owner_marked"


def test_hook_day_live_topic_denies_with_advisor(tmp_path):
    r, dec, _ = _run(tmp_path, _payload([_q(question="Выкатить в прод?")]), now=DAY)
    out = json.loads(r.stdout)
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "advisor (fable)" in reason and "Владелец:" in reason
    _, entries = _journal(dec)
    assert entries[0]["source"] == "advisor"


def test_hook_day_plain_denies_with_advisor(tmp_path):
    r, dec, basis_file = _run(tmp_path, _payload([_q()]), now=DAY)
    out = json.loads(r.stdout)
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "advisor (fable)" in reason and "A (Recommended)" in reason
    assert str(basis_file) in reason
    _, entries = _journal(dec)
    assert entries[0]["source"] == "advisor"


def test_hook_night_hint_names_advisor_and_astra(tmp_path):
    r, _, _ = _run(tmp_path, _payload([_q()]))
    reason = json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    for piece in ("advisor (fable)", "codex:codex-rescue", "gpt-6.3-astra"):
        assert piece in reason, piece


def test_hook_broken_input_day_empty_night_deny(tmp_path):
    # битый stdin днём
    dec = tmp_path / "dec-day"
    basis_file = tmp_path / "basis.md"
    basis_file.write_text(BASIS_TEXT, encoding="utf-8")
    env = {**os.environ, "HW_HOOK_TEST": "1", "HW_NOW": DAY,
           "HW_DECISIONS_DIR": str(dec), "HW_OWNER_BASIS": str(basis_file)}
    r_day = subprocess.run([sys.executable, str(HOOK)], input="это не json {{{",
                           capture_output=True, text=True, timeout=30, env=env)
    assert r_day.returncode == 0 and r_day.stdout == ""
    # тот же вход ночью
    env["HW_NOW"] = NIGHT
    env["HW_DECISIONS_DIR"] = str(tmp_path / "dec-night")
    r_night = subprocess.run([sys.executable, str(HOOK)], input="это не json {{{",
                             capture_output=True, text=True, timeout=30, env=env)
    assert r_night.returncode == 0
    reason = json.loads(r_night.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "(Recommended)" in reason


def test_hook_other_tool_name_silent(tmp_path):
    r, dec, _ = _run(tmp_path, _payload([_q()], tool_name="Bash"))
    assert r.returncode == 0 and r.stdout == ""


def test_hook_board_menu_day_passes_night_denies(tmp_path):
    board = [_q(question="Ждать ответ?", header="Доска решений",
                options=[{"label": "Ответил на доске", "description": ""},
                         {"label": "Отвечу позже", "description": ""}])]
    r_day, _, _ = _run(tmp_path, _payload(board), now=DAY)
    assert r_day.returncode == 0 and r_day.stdout == ""
    r_night, dec, _ = _run(tmp_path, _payload(board))
    out = json.loads(r_night.stdout)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    _, entries = _journal(dec)
    # днём пропуск доски тоже журналируется; последняя запись — ночная
    assert [e["source"] for e in entries] == ["board_wait", "night_deferred"]


def test_hook_missing_basis_file_still_works(tmp_path):
    r, dec, _ = _run(tmp_path, _payload([_q()]), basis=None)
    out = json.loads(r.stdout)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    _, entries = _journal(dec)
    assert len(entries[0]["basis_sha"]) == 12  # пустой базис — считанный sha, не ошибка


def test_hook_runs_without_subprocess_or_socket(tmp_path):
    """Сети и подпроцессов нет: подмена subprocess/socket на «взрыв» — хук зелёный."""
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(
        "import socket\nimport subprocess\n\n"
        "def _boom(*args, **kwargs):\n"
        "    raise AssertionError('сеть/subprocess запрещены в хуке')\n\n"
        "socket.socket = _boom\n"
        "socket.create_connection = _boom\n"
        "subprocess.run = _boom\n"
        "subprocess.Popen = _boom\n"
        "subprocess.check_output = _boom\n",
        encoding="utf-8")
    r, _, _ = _run(tmp_path, _payload([_q()]), now=DAY,
                   extra_env={"PYTHONPATH": str(site)})
    assert r.returncode == 0, r.stderr[-300:]
    assert "Traceback" not in r.stderr and "Traceback" not in r.stdout
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


# --- ExitPlanMode: ночью план ждёт утра, автоутверждения нет (возврат 1 Codex) ---


PLAN_U1 = "Задача владельца: наряд enh-aa3198, запуск B2 (ссылка на постановку)\n"
PLAN_U2 = "Совет fable: в рамках задачи — да; исключений — нет\n"


def _plan_payload(plan, now=NIGHT, plan_file=None):
    tool_input = {"plan": plan}
    if plan_file:
        tool_input["planFilePath"] = str(plan_file)
    return {"tool_name": "ExitPlanMode", "session_id": "t2", "tool_input": tool_input}


def _run_plan(tmp_path, payload, now=NIGHT):
    return _run(tmp_path, payload, now=now)


def _plan_journal(dec):
    _, entries = _journal(dec)
    return entries


def test_plan_night_perfect_plan_still_denies(tmp_path):
    # «идеальный» план по старым У1+У2+У3 — ночью всё равно deny: хук не может
    # подтвердить, что советника спрашивали (решение координатора, возврат 1 Codex)
    plan = PLAN_U1 + "1. Правка README.\n2. Правка тестов.\n" + PLAN_U2
    payload = _plan_payload(plan)
    r, dec, _ = _run_plan(tmp_path, payload)
    out = json.loads(r.stdout)
    body = out["hookSpecificOutput"]
    assert body["permissionDecision"] == "deny"
    assert "план утверждает владелец утром" in body["permissionDecisionReason"]
    assert "updatedInput" not in body
    entries = _plan_journal(dec)
    assert len(entries) == 1 and entries[0]["kind"] == "plan_deferred"
    assert entries[0]["plan_sha256"] == hashlib.sha256(plan.encode()).hexdigest()
    assert entries[0]["plan_len"] == len(plan)
    dumped = json.dumps(entries)
    assert "README" not in dumped and "session_id" not in dumped  # текста и id нет


def test_plan_night_any_plan_denies_with_same_message(tmp_path):
    plans = ("1. Правка README.\n",                       # нет У1/У2
             PLAN_U1 + "Обновить карточки товаров на витрине.\n" + PLAN_U2,
             PLAN_U1 + "Выкатить в прод.\n" + PLAN_U2)
    dec = None
    for i, plan in enumerate(plans):
        r, dec, _ = _run_plan(tmp_path, _plan_payload(plan))
        out = json.loads(r.stdout)
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "план утверждает владелец утром" in out["hookSpecificOutput"]["permissionDecisionReason"]
        entries = _plan_journal(dec)
        assert len(entries) == i + 1  # ровно одна строка на вызов
        assert entries[-1]["kind"] == "plan_deferred"
        assert entries[-1]["plan_sha256"] == hashlib.sha256(plan.encode()).hexdigest()


def test_plan_night_from_file_path_denies_file_not_read(tmp_path):
    plan_file = tmp_path / "plan.md"
    plan = PLAN_U1 + "Правка README и тестов.\n" + PLAN_U2
    plan_file.write_text(plan, encoding="utf-8")
    payload = {"tool_name": "ExitPlanMode", "session_id": "t2",
               "tool_input": {"planFilePath": str(plan_file)}}
    r, dec, _ = _run_plan(tmp_path, payload)
    body = json.loads(r.stdout)["hookSpecificOutput"]
    assert body["permissionDecision"] == "deny"
    entries = _plan_journal(dec)
    # файл плана не читается (возврат 4 Codex: чтение могло задержать ответ)
    assert entries[0]["plan_sha256"] == "" and entries[0]["plan_len"] == 0
    assert "plan_file" not in entries[0]  # пути в журнал не пишутся
    assert str(plan_file) not in json.dumps(entries)


def test_plan_night_broken_plan_file_path_denies(tmp_path):
    # битый planFilePath ночью — тот же deny
    payload = {"tool_name": "ExitPlanMode", "session_id": "t2",
               "tool_input": {"planFilePath": "/нет/такого/плана.md"}}
    r, dec, _ = _run_plan(tmp_path, payload)
    body = json.loads(r.stdout)["hookSpecificOutput"]
    assert body["permissionDecision"] == "deny"
    assert "план утверждает владелец утром" in body["permissionDecisionReason"]
    entries = _plan_journal(dec)
    assert len(entries) == 1 and entries[0]["kind"] == "plan_deferred"
    assert entries[0]["plan_sha256"] == "" and entries[0]["plan_len"] == 0


def test_plan_night_binary_plan_file_denies(tmp_path):
    # недекодируемый файл (ValueError) ночью — тот же deny, не падение
    plan_file = tmp_path / "plan.bin"
    plan_file.write_bytes(b"\xff\xfe\xff\x00plan")
    payload = {"tool_name": "ExitPlanMode", "session_id": "t2",
               "tool_input": {"planFilePath": str(plan_file)}}
    r, dec, _ = _run_plan(tmp_path, payload)
    body = json.loads(r.stdout)["hookSpecificOutput"]
    assert body["permissionDecision"] == "deny"
    assert _plan_journal(dec)[0]["plan_sha256"] == ""


def test_plan_day_silent(tmp_path):
    plan = PLAN_U1 + "Правка README и тестов.\n" + PLAN_U2
    r, dec, _ = _run_plan(tmp_path, _plan_payload(plan, now=DAY), now=DAY)
    assert r.returncode == 0 and r.stdout == ""
    assert _plan_journal(dec) == []


def test_plan_broken_input_night_denies_not_allows(tmp_path):
    payload = {"tool_name": "ExitPlanMode", "session_id": "t2", "tool_input": {}}
    r, dec, _ = _run_plan(tmp_path, payload)
    body = json.loads(r.stdout)["hookSpecificOutput"]
    assert body["permissionDecision"] == "deny"
    assert "updatedInput" not in body
    assert _plan_journal(dec)[0]["kind"] == "plan_deferred"


def test_night_deny_survives_broken_journal(tmp_path):
    """Сбой журнала ночью не глушит отказ (возврат 3 Codex)."""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    for payload in ({"tool_name": "ExitPlanMode", "tool_input": {"plan": "правка README"}},
                    {"tool_name": "AskUserQuestion", "tool_input": {"questions": [
                        {"question": "Как лучше?", "header": "Выбор",
                         "options": [{"label": "А (Recommended)"}, {"label": "Б"}]}]}}):
        r, _, _ = _run(tmp_path, payload,
                       extra_env={"HW_DECISIONS_DIR": str(blocker / "dec")})
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


# --- полная таблица исходов: день/ночь × вид входа (возврат 4 Codex) -------------

_PLAIN = [_q()]
_MARKED = [_q(header="Владелец: бюджет")]
_KEYBOARD = [_q(header="Keyboard", question="Replace the keyboard?",
                options=[{"label": "Yes"}, {"label": "No"}])]
_BOARD = [_q(options=BOARD_OPTS)]
_TABLE = [
    # (имя, вход: dict или сырая строка, ожидание днём, ожидание ночью)
    ("board", _payload(_BOARD), "pass", "deny"),
    ("marked", _payload(_MARKED), "pass", "deny"),
    ("plain", _payload(_PLAIN), "deny", "deny"),
    ("keyboard", _payload(_KEYBOARD), "deny", "deny"),
    ("plan", {"tool_name": "ExitPlanMode", "tool_input": {"plan": "1. README"}}, "pass", "deny"),
    ("broken_json", "{не json", "pass", "deny"),
    ("questions_not_list", {"tool_name": "AskUserQuestion", "tool_input": {"questions": "x"}},
     "deny", "deny"),
    ("questions_missing", {"tool_name": "AskUserQuestion", "tool_input": {}}, "deny", "deny"),
    ("tool_input_not_dict", {"tool_name": "AskUserQuestion", "tool_input": []}, "deny", "deny"),
    ("marked_plus_plain", _payload(_MARKED + _PLAIN), "deny", "deny"),
    ("board_plus_plain", _payload(_BOARD + _PLAIN), "deny", "deny"),
    ("board_plus_marked", _payload(_BOARD + _MARKED), "pass", "deny"),
    ("empty_questions", _payload([]), None, "deny"),
    ("tool_name_list", {"tool_name": [], "tool_input": {}}, "pass", "deny"),
    ("tool_name_missing", {"tool_input": {"questions": []}}, "pass", "deny"),
    ("deep_json", "[" * 20000 + "]" * 20000, "pass", "deny"),
    ("board_dup_option", _payload([_q(options=BOARD_OPTS + BOARD_OPTS[:1])]), "deny", "deny"),
    ("board_plus_empty", _payload(_BOARD + [{}]), None, "deny"),
    ("lone_surrogate_label", '{"tool_name":"AskUserQuestion","tool_input":{"questions":'
     '[{"options":[{"label":"\\ud800"}]}]}}', "deny", "deny"),
    ("other_tool", {"tool_name": "Bash", "tool_input": {"command": "ls"}}, "pass", "pass"),
]


def _run_raw(tmp_path, raw, now, broken_journal=False):
    dec = tmp_path / ("blocker" if broken_journal else "dec")
    if broken_journal:
        dec.write_text("x", encoding="utf-8")
        dec = dec / "dec"
    env = {**os.environ, "HW_HOOK_TEST": "1", "HW_NOW": now,
           "HW_DECISIONS_DIR": str(dec), "HW_OWNER_BASIS": str(tmp_path / "basis.md")}
    data = raw if isinstance(raw, str) else json.dumps(raw)
    return subprocess.run([sys.executable, str(HOOK)], input=data,
                          capture_output=True, text=True, timeout=30, env=env)


def _outcome(r):
    assert r.returncode == 0, r.stderr
    if r.stdout.strip() == "":
        return "pass"
    return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]


def test_outcome_table_day_night_broken_journal(tmp_path):
    for i, (name, raw, day, night) in enumerate(_TABLE):
        for broken in (False, True):
            case = tmp_path / f"{i}-{int(broken)}"
            case.mkdir()
            got_night = _outcome(_run_raw(case, raw, NIGHT, broken))
            assert got_night == night, (name, broken, "night", got_night)
            got_day = _outcome(_run_raw(case, raw, DAY, broken))
            if day is not None:
                assert got_day == day, (name, broken, "day", got_day)


def test_day_board_pass_is_journaled(tmp_path):
    r, dec, _ = _run(tmp_path, _payload([_q(options=BOARD_OPTS)]), now=DAY)
    assert r.returncode == 0 and r.stdout == ""
    _, entries = _journal(dec)
    assert [e["source"] for e in entries] == ["board_wait"]


def test_journal_refuses_symlink_in_parent(tmp_path):
    """Симлинк в любом компоненте пути журнала — запись не идёт (возврат Codex)."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    old = os.environ.get("HW_DECISIONS_DIR")
    os.environ["HW_DECISIONS_DIR"] = str(link / "dec")
    try:
        assert oq.journal({"time": "2026-11-23T22:00:00", "kind": "t"}) is None
    finally:
        if old is None:
            os.environ.pop("HW_DECISIONS_DIR", None)
        else:
            os.environ["HW_DECISIONS_DIR"] = old
    assert not (real / "dec").exists()


def test_broken_install_denies(tmp_path):
    """Модули хука не загружаются — отказ, а не падение с пропуском."""
    import shutil
    root = tmp_path / "co"
    (root / "hooks").mkdir(parents=True)
    shutil.copy2(HOOK, root / "hooks" / HOOK.name)
    (root / "orchestration").mkdir()  # пусто: night_window отсутствует
    r = subprocess.run([sys.executable, "-B", str(root / "hooks" / HOOK.name)],
                       input=json.dumps(_payload([_q()])), capture_output=True, text=True,
                       timeout=30, env={**os.environ, "HW_HOOK_TEST": "1", "HW_NOW": DAY})
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_journal_failure_never_changes_decision(monkeypatch, capsys):
    """Сбой сборки строки журнала (basis_sha) не снимает deny днём и ночью."""
    import io
    sys.path.insert(0, str(REPO / "hooks"))
    import owner_question_gate as h
    raw = json.dumps(_payload([_q()]))
    plan = json.dumps({"tool_name": "ExitPlanMode", "tool_input": {"plan": "x"}})
    monkeypatch.setattr(h.oq, "basis_sha", lambda: (_ for _ in ()).throw(OSError("boom")))
    monkeypatch.setattr(h.oq, "text_sha", lambda *_: (_ for _ in ()).throw(OSError("boom")))
    for when, data in ((datetime(2026, 11, 23, 12), raw), (datetime(2026, 11, 23, 23), raw),
                       (datetime(2026, 11, 23, 23), plan)):
        monkeypatch.setattr(h, "hook_now", lambda w=when: w)
        monkeypatch.setattr(sys, "stdin", io.StringIO(data))
        assert h.main() == 0
        out = capsys.readouterr().out
        assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny", (when, data)


def test_journal_dir_mode_forced_to_0700(tmp_path, monkeypatch):
    d = tmp_path / "dec"
    d.mkdir(mode=0o500)
    os.chmod(d, 0o500)
    monkeypatch.setenv("HW_DECISIONS_DIR", str(d))
    oq.journal({"time": "2026-11-23T22:00:00", "kind": "t"})
    assert (d.stat().st_mode & 0o777) == 0o700


# --- замыкание: после decide() исход не меняет ничто (возврат 3 Codex) -----------

_CORE = {"decide", "owner_marked", "has_owner_marker", "is_board_question",
         "is_board_menu", "_plain_label", "resolve", "_safe", "is_night"}
_HOOK_CORE = {"main", "_route", "_night_now", "handle_question", "handle_plan",
              "_print", "_deny", "_log", "hook_now", "is_night"}


def _aux_names(module, core):
    import inspect
    return sorted(n for n, f in vars(module).items()
                  if inspect.isfunction(f) and f.__module__ == module.__name__
                  and n not in core)


def _inproc(h, raw, when):
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    old_stdin, old_now = sys.stdin, h.hook_now
    sys.stdin, h.hook_now = io.StringIO(raw), (lambda: when)
    try:
        with redirect_stdout(buf):
            assert h.main() == 0
    finally:
        sys.stdin, h.hook_now = old_stdin, old_now
    out = buf.getvalue().strip()
    return "pass" if not out else json.loads(out)["hookSpecificOutput"]["permissionDecision"]


def test_aux_failure_never_changes_outcome(tmp_path, monkeypatch):
    sys.path.insert(0, str(REPO / "hooks"))
    import owner_question_gate as h
    monkeypatch.setenv("HW_DECISIONS_DIR", str(tmp_path / "dec"))
    monkeypatch.setenv("HW_OWNER_BASIS", str(tmp_path / "basis.md"))
    rows = [(n, raw) for n, raw, _, _ in _TABLE if isinstance(raw, dict)]
    times = (datetime(2026, 11, 23, 12), datetime(2026, 11, 23, 23))
    targets = [(oq, n) for n in _aux_names(oq, _CORE)] + \
              [(h, n) for n in _aux_names(h, _HOOK_CORE)]
    assert {"journal_path", "basis_sha", "recommended", "_journal_unsafe",
            "_question_entry"} <= {n for _, n in targets}
    for name, raw in rows:
        data = json.dumps(raw)
        for when in times:
            base = _inproc(h, data, when)
            for mod, fn in targets:
                def boom(*_a, **_k):
                    raise OSError("подмена")
                with monkeypatch.context() as m:
                    m.setattr(mod, fn, boom)
                    got = _inproc(h, data, when)
                assert got == base, (name, when.hour, f"{mod.__name__}.{fn}", base, got)


def test_night_plan_file_path_is_not_read(tmp_path):
    """Ночью ответ хука не ждёт файла плана: FIFO без писателя не блокирует."""
    fifo = tmp_path / "plan.fifo"
    os.mkfifo(fifo)
    payload = {"tool_name": "ExitPlanMode", "tool_input": {"planFilePath": str(fifo)}}
    r = _run_raw(tmp_path, payload, NIGHT)
    assert _outcome(r) == "deny"


def test_blocking_after_decision_does_not_delay_hook(tmp_path):
    """После решения хук завершается сразу: зависшее чтение базиса (FIFO без
    писателя) уходит в отдельный процесс, deny доходит (возврат 5 Codex)."""
    import time
    fifo = tmp_path / "basis.fifo"
    os.mkfifo(fifo)
    env = {**os.environ, "HW_HOOK_TEST": "1", "HW_HOOK_SYNC_JOURNAL": "0", "HW_NOW": NIGHT,
           "HW_DECISIONS_DIR": str(tmp_path / "dec"), "HW_OWNER_BASIS": str(fifo)}
    for payload in (_payload([_q()]), {"tool_name": "ExitPlanMode",
                                       "tool_input": {"plan": "1. README"}}):
        t0 = time.monotonic()
        r = subprocess.run([sys.executable, "-B", str(HOOK)], input=json.dumps(payload),
                           capture_output=True, text=True, timeout=5, env=env)
        assert time.monotonic() - t0 < 3
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_async_journal_is_written(tmp_path):
    """Без тестовой синхронизации журнал всё равно пишется (отдельным процессом)."""
    import time
    dec = tmp_path / "dec"
    env = {**os.environ, "HW_HOOK_TEST": "1", "HW_HOOK_SYNC_JOURNAL": "0", "HW_NOW": NIGHT,
           "HW_DECISIONS_DIR": str(dec), "HW_OWNER_BASIS": str(tmp_path / "b.md")}
    r = subprocess.run([sys.executable, "-B", str(HOOK)], input=json.dumps(_payload([_q()])),
                       capture_output=True, text=True, timeout=5, env=env)
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    for _ in range(50):
        if list(dec.glob("*.jsonl")):
            break
        time.sleep(0.1)
    _, entries = _journal(dec)
    assert entries and entries[0]["source"] == "night_advisor"


def test_resolve_never_touches_home_or_files(monkeypatch):
    """До вывода решения — никаких Path.home()/getpwuid и чтения файлов: их
    зависание теряло бы deny по таймауту хука (возврат 6 Codex)."""
    import pwd
    from pathlib import Path as _P

    calls = []  # счётчик, а не исключение: _safe() глотал бы исключение ловушки

    def trap(*_a, **_k):
        calls.append(1)
        raise OSError("обращение к системе до решения")
    monkeypatch.setattr(_P, "home", classmethod(lambda cls: trap()))
    monkeypatch.setattr(pwd, "getpwuid", trap)
    monkeypatch.setattr(_P, "read_text", lambda *a, **k: trap())
    monkeypatch.delenv("HOME", raising=False)
    for _, raw, _, _ in _TABLE:
        if not isinstance(raw, dict):
            continue
        qs = (raw.get("tool_input") or {}).get("questions")
        if not isinstance(qs, list) or not all(isinstance(q, dict) for q in qs):
            continue
        for when in (datetime(2026, 11, 23, 12), datetime(2026, 11, 23, 23)):
            r = oq.resolve(qs, when)
            assert r["action"] in ("allow", "deny")
    assert calls == []


def test_night_window_is_ci_protected():
    import ci_protected_guard as g
    prot = g.parse_protected((REPO / g.LIST_PATH).read_text(encoding="utf-8"))
    p = "orchestration/night_window.py"
    s = (REPO / p).read_text(encoding="utf-8")
    verdict = g.guard_internal([(p, s, s.replace("NIGHT_START = 22", "NIGHT_START = 23"))],
                               protected=prot)["verdict"]
    assert verdict != "allow"


def test_journal_fingerprint_covers_full_text():
    sys.path.insert(0, str(REPO / "hooks"))
    import owner_question_gate as h
    s = "a" * 200_001
    e = h._question_entry(datetime(2026, 11, 23), {"question": s}, "advisor")
    assert e["question_len"] == len(s) and e["question_sha256"] == oq.text_sha(s)
    p = h._plan_text({"tool_input": {"plan": s}})
    assert p == s
    assert h._plan_text({"tool_input": {"plan": " \n"}}) == " \n"
    head = "з" * 301
    he = h._question_entry(datetime(2026, 11, 23), {"header": head}, "advisor")
    assert he["header"] == head  # journal() сам переводит в sha256 и длину полного


@pytest.mark.parametrize("now,question,decision", [
    (NIGHT, "Какой подход?", "deny"),
    (NIGHT, "Владелец: решение?", "deny"),
    (DAY, "Какой подход?", "deny"),
    (DAY, "Владелец: решение?", "allow"),
])
def test_agy_question_policy(tmp_path, now, question, decision):
    payload = {"toolCall": {"name": "ask_question", "args": {"questions": [_q(question=question)]}}}
    r, _, _ = _run(tmp_path, payload, now=now)
    assert r.returncode == 0
    result = json.loads(r.stdout)
    assert result["decision"] == decision
    if decision == "deny" and not question.startswith("Владелец:"):
        assert "hw-run task --agent astra-pi --task-mode review" in result["reason"]
        assert "codex:codex-rescue" not in result["reason"]


def test_agy_board_menu_day_and_night(tmp_path):
    question = _q(question="Ждать ответ?", header="Доска решений", options=[
        {"label": "Ответил на доске", "description": ""},
        {"label": "Отвечу позже", "description": ""}])
    payload = {"toolCall": {"name": "ask_question", "args": {"questions": [question]}}}
    for now, expected in ((DAY, "allow"), (NIGHT, "deny")):
        r, _, _ = _run(tmp_path, payload, now=now)
        assert json.loads(r.stdout)["decision"] == expected


def test_codex_advisor_hint(tmp_path):
    payload = _payload([_q()], tool_name="request_user_input")
    r, _, _ = _run(tmp_path, payload, now=DAY)
    reason = json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "hw-run task --agent agy-argon --task-mode review" in reason
    assert "codex:codex-rescue" not in reason
