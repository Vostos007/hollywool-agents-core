"""skill_route (шаг 4b/J4): реестр SKILL.md, предфильтр до модели, топ-3,
fail-open при недоступности Jev, CLI (rc 0 всегда) и хук UserPromptSubmit.

Всё без живой сети: mock-бэкенд и подложный client.backend_ask.
"""
import io
import json
import sys

import pytest

from orchestration.jev import client, rules, skill_route
from orchestration.jev import skill_route_hook

LONG_DESC = "делает очень много разных полезных вещей " * 12  # > 160 знаков


def _skill_dir(tmp_path, names_descriptions):
    """Подложное дерево скиллов: [(имя, frontmatter-описание|None)]."""
    base = tmp_path / "skills"
    for name, description in names_descriptions:
        d = base / name
        d.mkdir(parents=True)
        if description is None:
            (d / "SKILL.md").write_text(f"# {name}\n\nтекст без frontmatter\n", encoding="utf-8")
        else:
            (d / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n",
                encoding="utf-8")
    return base


def _patch_ask(monkeypatch, probabilities):
    """Подложный ask: choice-ответ с заданными вероятностями; вызовы пишет в seen."""
    seen = []

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        seen.append({"state": state, "questions": questions})
        if "recheck" in questions:  # stage 2: лучший кандидат подтверждён
            best = max(probabilities, key=probabilities.get)
            scoped = {n: probabilities.get(n, 0.05) for n in questions["recheck"]["criteria"]}
            return ({"recheck": {"type": "choice", "choice": best,
                                 "probabilities": scoped},
                     **{f"fits_{n}": {"type": "noul", "noul": 0.9 if n == best else 0.1}
                        for n in scoped}},
                    {"input_tokens": 5, "cost": 0.00001})
        return ({"skill_route": {"type": "choice", "choice": next(iter(probabilities)),
                                 "probabilities": dict(probabilities)},
                 "need_skill": {"type": "noul", "noul": 0.9}},
                {"input_tokens": 5, "cost": 0.00001})

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    return seen


REGISTRY3 = {"alpha": "про альфа", "beta": "про бета", "gamma": "про гамма"}


@pytest.fixture(autouse=True)
def _isolated_skill_route_cache(tmp_path, monkeypatch):
    """Кэш маршрута (наряд v2 Task 7) — в tmp каждого теста: живой файл в
    orchestration/state не должен протекать между тестами и прогонами."""
    monkeypatch.setattr(skill_route, "_cache_path", lambda: tmp_path / "cache.json")


# (+) реестр из подложного дерева с 3 SKILL.md, описание обрезано до 160.

def test_registry_from_fake_tree_truncates_description(tmp_path):
    base = _skill_dir(tmp_path, [
        ("alpha", LONG_DESC),
        ("beta", None),
        ("gamma", "короткое описание"),
        ("noskill", None),  # каталог без SKILL.md — не входит
    ])
    (base / "noskill" / "SKILL.md").unlink()
    registry = skill_route.skill_registry([base])
    assert set(registry) == {"alpha", "beta", "gamma"}
    assert len(registry["alpha"]) == 160, "описание обязано обрезаться до 160 знаков"
    assert registry["alpha"].startswith("делает очень много")
    assert registry["beta"] == "beta", "нет frontmatter — имя каталога"
    assert registry["gamma"] == "короткое описание"


def test_registry_default_dirs_from_env(tmp_path, monkeypatch):
    base = _skill_dir(tmp_path, [("only", "единственный скилл")])
    monkeypatch.setenv("JEV_SKILL_DIRS", str(base))
    assert skill_route.skill_registry() == {"only": "единственный скилл"}


# (+) mock даёт top из 3 с суммой p <= 1; мутация SKILL_ROUTE_TOP -> 1 красит
# «топ из трёх» (mutation_run.txt).

def test_mock_backend_confirms_first_candidate():
    """(+) mock: noul-ответы всегда 1.0 — оба гейта пройдены, побеждает первый
    кандидат батча (равномерный choice-mock), ровно один совет (v2)."""
    registry = {f"skill{i}": f"описание {i}" for i in range(7)}
    result = skill_route.route("добавь тест на расчёт маржи в сервисе цен", registry,
                               backend="mock")
    assert result.degraded is False and result.reason == ""
    assert len(result.top) == 1 and result.top[0][0] == "skill0"
    assert result.need == 1.0 and result.confirm == 1.0


def test_route_sorts_by_probability_desc(tmp_path, monkeypatch):
    _patch_ask(monkeypatch, {"gamma": 0.08, "alpha": 0.61, "beta": 0.20, "delta": 0.11})
    result = skill_route.route("перепиши страницу доставки в магазине", REGISTRY3 | {"delta": "про дельту"})
    assert [name for name, _p in result.top] == ["alpha"], "v2: один подтверждённый победитель"
    assert result.top[0] == ("alpha", 0.61)
    assert result.confirm == pytest.approx(0.9)


# (-) короткий текст -> предфильтр, запроса нет.

def test_cli_short_prompt_is_prefiltered_ask_not_called(monkeypatch, capsys):
    seen = _patch_ask(monkeypatch, {"alpha": 1.0})
    monkeypatch.setattr(skill_route, "skill_registry", lambda: REGISTRY3)
    rc = skill_route.main(["--prompt", "статус"])
    out = capsys.readouterr().out
    assert rc == 0 and out.rstrip("\n") == "jev-route: —  (предфильтр)"
    assert seen == [], "при предфильтре ask обязан быть не вызван"


def test_route_slash_command_is_prefiltered(monkeypatch):
    seen = _patch_ask(monkeypatch, {"alpha": 1.0})
    result = skill_route.route("/ctx найди уроки про деплой витрины", REGISTRY3)
    assert result.top == [] and result.degraded is False and result.reason == "предфильтр"
    assert seen == []


def test_route_lone_pasted_block_is_prefiltered(monkeypatch):
    seen = _patch_ask(monkeypatch, {"alpha": 1.0})
    prompt = "<pasted_content id=\"x\">весь смысл сообщения в длинной вставке</pasted_content>"
    result = skill_route.route(prompt, REGISTRY3)
    assert result.reason == "предфильтр" and result.top == [] and seen == []


def test_route_pasted_block_with_real_text_still_routes(monkeypatch):
    seen = _patch_ask(monkeypatch, {"alpha": 0.9})
    prompt = ("проверь формулы маржи <pasted_content id=\"x\">вставка на тысячу знаков"
              "</pasted_content> и допиши тесты на расчёт")
    result = skill_route.route(prompt, REGISTRY3)
    assert result.top == [("alpha", 0.9)] and len(seen) == 2, "stage 1 + stage 2"


# (-) JevUnavailable -> degraded, top=[], rc 0.

def test_cli_jev_unavailable_degrades_rc_zero(monkeypatch, capsys):
    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        raise client.JevUnavailable("OPENROUTER_API_KEY не задан")

    monkeypatch.setattr(client, "backend_ask", fake_ask)
    monkeypatch.setattr(skill_route, "skill_registry", lambda: REGISTRY3)
    rc = skill_route.main(["--prompt", "почини сортировку заказов в админке", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload == {"top": [], "degraded": True,
                       "reason": "jev недоступен: OPENROUTER_API_KEY не задан",
                       "need": 0.0, "confirm": 0.0}


# (+) 300 подложных скиллов -> реестр 255 и строка в stderr.

def test_registry_over_255_is_not_truncated(tmp_path, capsys):
    """(+/−) наряд v2: реестр НЕ режется — ограничение 255 переносится в батчи
    route(); отрезание хвоста по алфавиту (154 скилла были невидимы) убрано."""
    base = _skill_dir(tmp_path, [(f"skill{i:03d}", None) for i in range(300)])
    registry = skill_route.skill_registry([base])
    assert len(registry) == 300
    assert "255" not in capsys.readouterr().err


def test_route_ranks_every_batch_and_merges(monkeypatch):
    """(+) 600 скиллов → 3 choice-запроса по ≤255; топы батчей сливаются.
    Мутация «вернуть один запрос» красит: calls станет 1, а не 3."""
    calls = []

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        if "recheck" in questions:
            win = next(iter(questions["recheck"]["criteria"]))
            return ({"recheck": {"type": "choice", "choice": win,
                                 "probabilities": {n: (0.8 if n == win else 0.1)
                                                   for n in questions["recheck"]["criteria"]}},
                     **{f"fits_{n}": {"type": "noul", "noul": 0.9 if n == win else 0.1}
                        for n in questions["recheck"]["criteria"]}},
                    {"input_tokens": 1})
        names = list(questions["skill_route"]["criteria"])
        calls.append(names)
        top_name = names[0]
        return ({"skill_route": {"type": "choice", "choice": top_name,
                                 "probabilities": {n: (0.9 if n == top_name else 0.05)
                                                   for n in names}},
                 "need_skill": {"type": "noul", "noul": 0.9}},
                {"input_tokens": 1})
    monkeypatch.setattr(client, "backend_ask", fake_ask)
    monkeypatch.setattr(skill_route, "_full_desc", lambda name, registry: f"полное {name}")
    reg = {f"s{i:03d}": "d" for i in range(600)}
    route = skill_route.route("задача про сборку pdf отчёта", reg)
    assert len(calls) == 3, "три батча stage 1 — по одному choice-запросу каждый"
    assert sum(len(b) for b in calls) == 600
    assert len(route.top) == 1, "v2: после stage 2 остаётся максимум один"


def test_registry_missing_dir_is_empty(tmp_path, capsys):
    registry = skill_route.skill_registry([tmp_path / "нет-такого-каталога"])
    assert registry == {}
    assert capsys.readouterr().err == ""


# Вопрос rules: живая форма choice — criteria-запись.

def test_rules_skill_route_question_uses_criteria_record():
    assert rules.SKILL_ROUTE_TOP == 3 and rules.SKILL_ROUTE_MIN_PROMPT == 12
    question = rules.skill_route_question(REGISTRY3)
    assert set(question) == {"skill_route", "need_skill"}
    assert question["need_skill"]["type"] == "noul"
    body = question["skill_route"]
    assert body["type"] == "choice" and body["criteria"] == REGISTRY3
    assert "options" not in body and "choices" not in body
    assert body["instructions"] == rules.SKILL_ROUTE["instructions"]


# (+) хук печатает пусто при degraded и одну строку при top.

def _patch_cli(monkeypatch, payload, rc=0):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "kwargs": kwargs})
        import types
        return types.SimpleNamespace(returncode=rc, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(skill_route_hook.subprocess, "run", fake_run)
    return calls


def _hook_stdin(monkeypatch, data):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(data)))


def test_hook_prints_single_line_when_top(monkeypatch, capsys):
    calls = _patch_cli(monkeypatch, {"top": [["a", 0.61], ["b", 0.20], ["c", 0.08]],
                                     "degraded": False, "reason": ""})
    _hook_stdin(monkeypatch, {"prompt": "добавь тест на расчёт маржи"})
    assert skill_route_hook.main() == 0
    out = capsys.readouterr().out
    assert out == ("Jev советует скилл a (p=0.61): загрузи его инструментом Skill, "
                   "если задача о a\n"), "полоса выбора: 0.61 — совет, не топ-3"
    assert len(calls) == 1 and calls[0]["cmd"][1:3] == ["-m", "orchestration.jev.skill_route"]
    assert "--keyed" in calls[0]["cmd"] and "--json" in calls[0]["cmd"]


def test_hook_prints_nothing_when_degraded(monkeypatch, capsys):
    _patch_cli(monkeypatch, {"top": [], "degraded": True, "reason": "jev недоступен: нет ключа"})
    _hook_stdin(monkeypatch, {"prompt": "любая задача подлиннее двенадцати знаков"})
    assert skill_route_hook.main() == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("payload,rc", [
    ({"top": [], "degraded": False, "reason": "предфильтр"}, 0),
    ({"top": [], "degraded": True, "reason": "x"}, 1),
    ("не json", 0),
])
def test_hook_silent_on_prefilter_and_errors(monkeypatch, capsys, payload, rc):
    _patch_cli(monkeypatch, payload, rc=rc)
    _hook_stdin(monkeypatch, {"prompt": "задача"})
    assert skill_route_hook.main() == 0
    assert capsys.readouterr().out == ""


def test_hook_bad_stdin_json_is_silent_rc_zero(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("не json"))
    assert skill_route_hook.main() == 0
    assert capsys.readouterr().out == ""


def test_hook_passes_project_skill_dirs(monkeypatch, tmp_path):
    """Хук отдаёт подпроцессу JEV_SKILL_DIRS = домашние + <cwd>/.claude/skills."""
    from orchestration.jev import skill_route_hook as hook
    seen = {}

    def fake_run(argv, **kw):
        seen["env"] = kw["env"]

        class P:
            returncode = 0
            stdout = '{"top": [["seo-audit", 0.6]], "degraded": false, "reason": ""}'
        return P()

    monkeypatch.setattr(hook.subprocess, "run", fake_run)
    hint = hook.route_hint("сделай SEO-аудит категорий", str(tmp_path))
    assert hint and "seo-audit" in hint
    dirs = seen["env"]["JEV_SKILL_DIRS"].split(":")
    assert str(tmp_path / ".claude" / "skills") in dirs
    assert dirs[0].endswith("/.claude/skills")


def test_hook_discovers_all_shell_roots_and_installed_collections(monkeypatch, tmp_path):
    from pathlib import Path
    from orchestration.jev import skill_route_hook as hook, skill_route

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    roots = [home / ".claude/skills", home / ".codex/skills",
             home / ".gemini/config/skills", home / ".agents/skills",
             home / ".gemini/config/skills/own", home / ".codex/skills/.system",
             tmp_path / "project/.codex/skills"]
    for i, root in enumerate(roots):
        skill = root / f"skill-{i}"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\ndescription: skill {i}\n---\nbody {i}")
    dirs = hook.skill_dirs(str(tmp_path / "project"))
    registry = skill_route.skill_registry([Path(p) for p in dirs.split(":")])
    assert all(f"skill-{i}" in registry for i in range(len(roots)))
    assert all(hook._skill_file(f"skill-{i}", dirs) == root / f"skill-{i}/SKILL.md"
               for i, root in enumerate(roots))


def test_duplicate_skill_uses_same_first_root_for_description_and_body(monkeypatch, tmp_path):
    from pathlib import Path
    from orchestration.jev import skill_route_hook as hook, skill_route

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    for directory, label in ((tmp_path / ".claude/skills", "first"),
                             (tmp_path / ".codex/skills", "second")):
        skill = directory / "ticket08-duplicate"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\ndescription: {label}\n---\n{label} body")
    dirs = hook.skill_dirs(None)
    registry = skill_route.skill_registry([Path(p) for p in dirs.split(":")])
    path = hook._skill_file("ticket08-duplicate", dirs)
    assert registry["ticket08-duplicate"] == "first"
    assert path.read_text().endswith("first body")


# Наряд jev-route-more-clis: формат Antigravity (agy) — JEV_HOOK_FORMAT=antigravity
# печатает inject_steps/system_message вместо голой строки; вход — HookArgs JSON
# (lastUserInput, workspacePaths), три текущих CLI не меняют поведения.

def test_hook_antigravity_json_on_last_user_input(monkeypatch, capsys):
    """(+) agy: подсказка уезжает как inject_steps → system_message."""
    _patch_cli(monkeypatch, {"top": [["seo-audit", 0.61], ["tdd", 0.20]], "degraded": False, "reason": ""})
    _hook_stdin(monkeypatch, {"lastUserInput": "сделай SEO-аудит категории пряжи",
                              "workspacePaths": ["/tmp/proj"], "conversationId": "c1"})
    monkeypatch.setenv("JEV_HOOK_FORMAT", "antigravity")
    assert skill_route_hook.main() == 0
    out = capsys.readouterr().out.strip()
    data = json.loads(out)
    hint = data["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert hint.startswith("Jev советует скилл seo-audit (p=0.61):"), \
        "полоса выбора: 0.61 — совет в injectSteps"
    assert "загрузи его инструментом Skill" in hint


def test_hook_plain_line_for_last_user_input_without_format(monkeypatch, capsys):
    """(+) без JEV_HOOK_FORMAT вход agy-формата всё равно маршрутизируется,
    stdout — прежняя одна строка (контракт трёх текущих CLI не сломан)."""
    monkeypatch.delenv("JEV_HOOK_FORMAT", raising=False)
    _patch_cli(monkeypatch, {"top": [["seo-audit", 0.61]], "degraded": False, "reason": ""})
    _hook_stdin(monkeypatch, {"last_user_input": "сделай SEO-аудит категории пряжи"})
    assert skill_route_hook.main() == 0
    out = capsys.readouterr().out
    assert out.startswith("Jev советует скилл seo-audit (p=0.61):") and out.endswith("\n")


def test_hook_antigravity_silent_when_degraded(monkeypatch, capsys):
    """(-) agy: degraded — пустой stdout, никакого JSON."""
    _patch_cli(monkeypatch, {"top": [], "degraded": True, "reason": "jev недоступен"})
    _hook_stdin(monkeypatch, {"lastUserInput": "задача подлиннее двенадцати знаков"})
    monkeypatch.setenv("JEV_HOOK_FORMAT", "antigravity")
    assert skill_route_hook.main() == 0
    assert capsys.readouterr().out == ""


# Живая проба agy (наряд jev-route-more-clis): HookArgs НЕ содержит текст ввода —
# только transcriptPath (JSONL) и invocationNum; маршрут читает последний
# <USER_REQUEST> из транскрипта и только при invocationNum 0.

def _agy_payload(tmp_path, invocation_num, transcript):
    tp = tmp_path / "transcript_full.jsonl"
    tp.write_text(transcript, encoding="utf-8")
    return {"conversationId": "c1", "invocationNum": invocation_num,
            "transcriptPath": str(tp),
            "workspacePaths": [str(tmp_path / "proj")]}


AGY_TRANSCRIPT = (
    '{"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\\n'
    'предыдущий вопрос про другое\\n</USER_REQUEST>\\n"}\n'
    '{"type": "MODEL_RESPONSE", "content": "ответ"}\n'
    '{"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\\n'
    'сделай SEO-аудит категории пряжи на немецкой локали\\n</USER_REQUEST>\\n'
    '<ADDITIONAL_METADATA>\\nвремя\\n</ADDITIONAL_METADATA>\\n"}\n')


def test_hook_antigravity_reads_prompt_from_transcript(monkeypatch, capsys, tmp_path):
    """(+) agy: invocationNum 0 — маршрут по последнему <USER_REQUEST> транскрипта."""
    _patch_cli(monkeypatch, {"top": [["seo-audit", 0.61]], "degraded": False, "reason": ""})
    _hook_stdin(monkeypatch, _agy_payload(tmp_path, 0, AGY_TRANSCRIPT))
    monkeypatch.setenv("JEV_HOOK_FORMAT", "antigravity")
    assert skill_route_hook.main() == 0
    out = json.loads(capsys.readouterr().out.strip())
    assert out["injectSteps"][0]["systemMessage"]["systemMessage"].startswith(
        "Jev советует скилл seo-audit (p=0.61):")


def test_hook_antigravity_skips_not_first_invocation(monkeypatch, capsys, tmp_path):
    """(-) agy: invocationNum 1 (продолжение каскада) — CLI не зовётся вовсе."""
    calls = _patch_cli(monkeypatch, {"top": [["seo-audit", 0.61]], "degraded": False, "reason": ""})
    _hook_stdin(monkeypatch, _agy_payload(tmp_path, 1, AGY_TRANSCRIPT))
    monkeypatch.setenv("JEV_HOOK_FORMAT", "antigravity")
    assert skill_route_hook.main() == 0
    assert capsys.readouterr().out == "" and calls == []


# Диалект Hermes (аддендум наряда): shell-хук pre_llm_call из config.yaml, вход
# {hook_event_name, extra{user_message, is_first_turn}}, stdout {"context": …},
# реестр ~/.hermes/skills, маршрут только на первом ходу сессии.

HERMES_TOP = {"top": [["graphify", 0.61], ["mcp", 0.20]], "degraded": False, "reason": ""}


def test_hook_hermes_first_turn_prints_context(monkeypatch, capsys, tmp_path):
    """(+) hermes: первый ход — {"context": строка}; подпроцессу — реестр
    ~/.hermes/skills и cwd из payload."""
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = {}

    def fake_run(argv, **kw):
        seen.update(kw)
        seen["cmd"] = argv

        class P:
            returncode = 0
            stdout = json.dumps(HERMES_TOP)
        return P()

    monkeypatch.setattr(skill_route_hook.subprocess, "run", fake_run)
    _hook_stdin(monkeypatch, {"hook_event_name": "pre_llm_call",
                              "session_id": "s1", "cwd": "/tmp/proj",
                              "extra": {"user_message": "сделай SEO-аудит категории пряжи",
                                        "is_first_turn": True}})
    assert skill_route_hook.main() == 0
    out = json.loads(capsys.readouterr().out.strip())
    assert out["context"].startswith("Jev советует скилл graphify (p=0.61):")
    assert seen["env"]["JEV_SKILL_DIRS"] == str(tmp_path / ".hermes" / "skills")
    assert seen["cwd"] == str(skill_route_hook.AGENTS_HOME)
    assert "сделай SEO-аудит категории пряжи" in seen["cmd"], \
        "текст задачи уходит в CLI элементом argv (литералом, не через оболочку)"


def test_hook_hermes_not_first_turn_silent(monkeypatch, capsys):
    """(-) hermes: не первый ход — CLI не зовётся вовсе (каждый вызов модели
    внутри хода не должен переспрашивать Jev)."""
    calls = _patch_cli(monkeypatch, HERMES_TOP)
    _hook_stdin(monkeypatch, {"hook_event_name": "pre_llm_call",
                              "extra": {"user_message": "второй ход", "is_first_turn": False}})
    assert skill_route_hook.main() == 0
    assert capsys.readouterr().out == "" and calls == []


def test_hook_hermes_other_event_silent(monkeypatch, capsys):
    """(-) hermes: чужое событие (post_llm_call) — молчание."""
    calls = _patch_cli(monkeypatch, HERMES_TOP)
    _hook_stdin(monkeypatch, {"hook_event_name": "post_llm_call",
                              "extra": {"user_message": "x" * 40, "is_first_turn": True}})
    assert skill_route_hook.main() == 0
    assert capsys.readouterr().out == "" and calls == []


def test_hook_hermes_degraded_silent(monkeypatch, capsys):
    """(-) hermes: degraded — пустой stdout."""
    _patch_cli(monkeypatch, {"top": [], "degraded": True, "reason": "нет ключа"})
    _hook_stdin(monkeypatch, {"hook_event_name": "pre_llm_call",
                              "extra": {"user_message": "задача подлиннее двенадцати знаков",
                                        "is_first_turn": True}})
    assert skill_route_hook.main() == 0
    assert capsys.readouterr().out == ""


# Наряд jev-skill-router-v2 Task 3: noul-гейт «нужен ли скилл вообще».

def test_route_silent_when_no_skill_needed(monkeypatch):
    """(-) need_skill ниже порога: подсказки нет вообще, причина названа.
    Мутация «убрать гейт» красит этот тест (top перестаёт быть пустым)."""
    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        assert "need_skill" in questions, "гейт идёт в том же запросе, без второго"
        names = list(questions["skill_route"]["criteria"])
        return ({"skill_route": {"type": "choice", "choice": names[0],
                                 "probabilities": {n: 1.0 / len(names) for n in names}},
                 "need_skill": {"type": "noul", "noul": 0.05}},
                {"input_tokens": 5})
    monkeypatch.setattr(client, "backend_ask", fake_ask)
    route = skill_route.route("проверь работы идут, ничего не зависло?", REGISTRY3)
    assert route.top == []
    assert "скилл не нужен" in route.reason
    assert route.need == pytest.approx(0.05)


def test_route_passes_when_skill_needed(monkeypatch):
    """(+) need_skill выше порога: маршрут работает как раньше."""
    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        if "recheck" in questions:
            win = next(iter(questions["recheck"]["criteria"]))
            return ({"recheck": {"type": "choice", "choice": win,
                                 "probabilities": {n: (0.7 if n == win else 0.1)
                                                   for n in questions["recheck"]["criteria"]}},
                     **{f"fits_{n}": {"type": "noul", "noul": 0.9 if n == win else 0.1}
                        for n in questions["recheck"]["criteria"]}},
                    {"input_tokens": 5})
        names = list(questions["skill_route"]["criteria"])
        return ({"skill_route": {"type": "choice", "choice": names[0],
                                 "probabilities": {n: 0.6 if n == names[0] else 0.1
                                                   for n in names}},
                 "need_skill": {"type": "noul", "noul": 0.9}},
                {"input_tokens": 5})
    monkeypatch.setattr(client, "backend_ask", fake_ask)
    monkeypatch.setattr(skill_route, "_full_desc", lambda name, registry: f"полное {name}")
    route = skill_route.route("собери pdf отчёт из таблиц", REGISTRY3)
    assert len(route.top) == 1 and route.top[0][1] == pytest.approx(0.7)
    assert route.need == pytest.approx(0.9)


# Наряд jev-skill-router-v2 Task 5: перемешивание против позиционного смещения.

def test_seed_order_deterministic_and_prompt_dependent():
    """(+/−) тот же промпт — тот же порядок; другой промпт — другой порядок;
    множество имён неизменно (jaggedness #8: choice тянется к первому варианту)."""
    names = [f"s{i:03d}" for i in range(300)]
    a1 = skill_route._seed_order(names, "задача про seo")
    a2 = skill_route._seed_order(names, "задача про seo")
    b = skill_route._seed_order(names, "задача про докер")
    assert a1 == a2
    assert a1 != b
    assert sorted(a1) == sorted(names)


# Наряд jev-skill-router-v2 Task 6: stage 2 — перепроверка кандидатов полным описанием.

def _two_stage_ask(monkeypatch, fits_winner=0.9, pick_p=0.8):
    """Фейк двух стадий: stage 1 — батч+гейт; stage 2 — recheck с fits по победителю."""
    stage1 = []

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        if "recheck" in questions:
            names = list(questions["recheck"]["criteria"])
            win = names[0]
            answers = {"recheck": {"type": "choice", "choice": win,
                                   "probabilities": {n: (pick_p if n == win else 0.1)
                                                     for n in names}}}
            answers.update({f"fits_{n}": {"type": "noul",
                                          "noul": fits_winner if n == win else 0.1}
                            for n in names})
            return (answers, {"input_tokens": 2})
        names = list(questions["skill_route"]["criteria"])
        stage1.append(names)
        return ({"skill_route": {"type": "choice", "choice": names[0],
                                 "probabilities": {n: (0.6 if n == names[0] else 0.1)
                                                   for n in names}},
                 "need_skill": {"type": "noul", "noul": 0.9}},
                {"input_tokens": 1})
    monkeypatch.setattr(client, "backend_ask", fake_ask)
    return stage1


def test_recheck_confirms_single_winner(monkeypatch):
    """(+) stage 2 подтверждает: ровно один скилл, confirm заполнен."""
    _two_stage_ask(monkeypatch)
    monkeypatch.setattr(skill_route, "_full_desc", lambda name, registry: f"полное {name}")
    route = skill_route.route("собери pdf отчёт из таблиц", REGISTRY3)
    assert len(route.top) == 1
    assert route.top[0][1] == pytest.approx(0.8)
    assert route.confirm >= rules.CONFIRM_THRESHOLD


def test_recheck_rejects_all_when_nothing_fits(monkeypatch):
    """(-) все fits низкие: подсказки нет, причина «stage 2 отклонил»."""
    _two_stage_ask(monkeypatch, fits_winner=0.05, pick_p=0.8)
    monkeypatch.setattr(skill_route, "_full_desc", lambda name, registry: f"полное {name}")
    route = skill_route.route("собери pdf отчёт из таблиц", REGISTRY3)
    assert route.top == []
    assert "stage 2" in route.reason


# Наряд jev-skill-router-v2 Task 7: кэш по отпечатку «промпт + реестр + правила».

def test_cache_hit_skips_http_and_roster_change_invalidates(monkeypatch, tmp_path):
    """(+/−) тот же промпт и реестр — второй ход из кэша (один HTTP);
    смена реестра — снова запрос. Мутация «убрать кэш» красит: вызовов станет 2."""
    calls = []

    def fake_ask(state, questions, *, backend=None, model=client.DEFAULT_MODEL, timeout=20):
        calls.append(1)
        if "recheck" in questions:
            win = next(iter(questions["recheck"]["criteria"]))
            return ({"recheck": {"type": "choice", "choice": win,
                                 "probabilities": {n: (0.8 if n == win else 0.1)
                                                   for n in questions["recheck"]["criteria"]}},
                     **{f"fits_{n}": {"type": "noul", "noul": 0.9 if n == win else 0.1}
                        for n in questions["recheck"]["criteria"]}},
                    {"input_tokens": 1})
        names = list(questions["skill_route"]["criteria"])
        win = names[0]
        return ({"skill_route": {"type": "choice", "choice": win,
                                 "probabilities": {n: (0.6 if n == win else 0.1) for n in names}},
                 "need_skill": {"type": "noul", "noul": 0.9}},
                {"input_tokens": 1})
    monkeypatch.setattr(client, "backend_ask", fake_ask)
    monkeypatch.setattr(skill_route, "_full_desc", lambda name, registry: f"полное {name}")
    monkeypatch.setattr(skill_route, "_cache_path", lambda: tmp_path / "cache.json")
    reg = {"x": "про икс", "y": "про игрек"}
    first = skill_route.route("задача про seo аудит", reg)
    second = skill_route.route("задача про seo аудит", reg)
    assert len(calls) == 2, "stage1+stage2 один раз; второй ход — из кэша"
    assert second.top == first.top and second.need == first.need
    skill_route.route("задача про seo аудит", reg | {"z": "про зет"})
    assert len(calls) == 4, "реестр сменился — отпечаток другой, снова HTTP"


def test_cache_not_used_for_prefiltered(monkeypatch, tmp_path):
    """(-) предфильтр раньше кэша: короткий промпт не читает и не пишет кэш."""
    monkeypatch.setattr(skill_route, "_cache_path", lambda: tmp_path / "cache.json")
    skill_route.route("коротко", {"x": "d"})  # 7 знаков < 12 — предфильтр
    assert not (tmp_path / "cache.json").exists()


# Наряд v2 Task 9: автоматика полос не ходит в модель — предфильтр.

def test_lane_plumbing_is_prefiltered(monkeypatch):
    """(-) «Каталог задачи», вердикты, сторож, unlazy — совет скилла не нужен:
    наряд уже правит работой. Запроса к Jev нет."""
    calls = []
    monkeypatch.setattr(client, "backend_ask",
                        lambda *a, **k: calls.append(1) or ({}, {}))
    for prompt in ("Каталог задачи: workspaces/x/.agent/artifacts/task_1 (относительный путь в тексте)",
                   "[автоматически, не владелец] ВОЗВРАТ attempt 2, HEAD 81a219",
                   "Ты полоса deploy-uv-path в дереве .herdr/worktrees (относительный путь)",
                   "unlazy: 7 gate(s) unmet: G1 живой: `node scripts/"):
        route = skill_route.route(prompt, REGISTRY3)
        assert route.top == [] and "предфильтр" in route.reason, prompt[:40]
    assert calls == []
