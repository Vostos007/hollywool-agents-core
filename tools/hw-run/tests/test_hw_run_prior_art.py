"""Раздел «Готовые решения» в задании на правку (владелец 24.09 и 15.12: искать готовое прежде своего)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run


def brief(section: str) -> str:
    return "# Задание\nСделай X.\n\n" + section + "\n\n## Границы\nТолько tools/x.py, ссылка https://example.org здесь не в счёт.\n"


@pytest.mark.parametrize("section", [
    "## Готовые решения\nhttps://github.com/org/lib — берём их парсер.",
    "## Prior art\nnone found — queries: \"python tar member name regex\"",
    "### готовые решения\nНе найдено. Запросы: «php class index from git blobs», «twig function registry static»",
    "## Готовые решения\nне применимо: правка одной константы",
    "## Готовые решения:\nn/a: only a test fixture changes",
])
def test_section_with_evidence_passes(section):
    assert hw_run.prior_art_problem(brief(section)) is None


@pytest.mark.parametrize("prompt", [
    "Сделай X, ссылки https://example.org нет в разделе.",          # раздела нет вовсе
    brief("## Готовые решения\nпосмотрел, ничего нет"),             # без доказательства поиска
    brief("## Готовые решения\nне найдено"),                         # без запросов
    brief("## Готовые решения\nне применимо:"),                      # без причины
    brief("## Готовые решения\n"),                                   # ссылка ниже, в чужом разделе
    "Текст про «Готовые решения» без заголовка: https://example.org",
])
def test_missing_or_empty_section_is_refused(prompt):
    assert hw_run.prior_art_problem(prompt) == hw_run.PRIOR_ART_HELP


def _task(prompt, *extra):
    return hw_run.main(["task", "--agent", "glm-pi", "--plan-only", *extra, prompt])


def test_cli_refuses_implementation_without_section(monkeypatch, capsys, tmp_path):
    called = []
    monkeypatch.setattr(hw_run, "plan_task", lambda *a, **k: called.append(1) or {})
    code = _task("Сделай X.", "--task-mode", "implementation", "--workdir", str(tmp_path))
    assert code != 0 and not called
    out = capsys.readouterr()
    assert "Готовые решения" in out.out + out.err


def test_cli_write_alias_is_checked_too(monkeypatch, capsys, tmp_path):
    called = []
    monkeypatch.setattr(hw_run, "plan_task", lambda *a, **k: called.append(1) or {})
    assert _task("Сделай X.", "--write", "--workdir", str(tmp_path)) != 0 and not called


def test_cli_passes_implementation_with_section(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(hw_run, "plan_task", lambda *a, **k: called.append(1) or {})
    _task(brief("## Готовые решения\nне применимо: опечатка"), "--task-mode", "implementation",
          "--workdir", str(tmp_path))
    assert called


def test_cli_review_needs_no_section(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(hw_run, "plan_task", lambda *a, **k: called.append(1) or {})
    _task("Проверь дифф.", "--task-mode", "review")
    assert called


def test_night_brief_carries_the_section():
    import hw_night
    assert hw_run.prior_art_problem(hw_night._brief_text({"sig": "s", "count": 1})) is None


@pytest.mark.parametrize("prompt", [
    "## Prior art\r\nhttps://example.org\r\n",                                 # CRLF из файла
    "## Prior art\n### Libraries\nhttps://example.org\n## Scope\nx\n",          # вложенный заголовок
    "## Готовые решения\nЗапрос «git diff parser» — не найдено.\n",            # запрос перед итогом
    "   ## Готовые решения\nне применимо: опечатка\n",                         # отступ заголовка
    "## Готовые решения ##\n**Не применимо:** правка одной константы\n",       # закрывающие #, жирный
    "## Готовые решения\nне применимо: `hw_run.py` уже содержит решение\n",
    "## Готовые решения\n```bash\n# search\n```\nhttps://github.com/org/lib\n",  # «# » в shell не конец
    "## Готовые решения\nНе найдено. Запросы: “python tar parser”\n",          # типографские кавычки
    "## Готовые решения\nНе найдено. Запросы: „разбор tar“\n",
    "## Готовые решения\nне\nнайдено — «python parsing\nmarkdown»\n",           # перенос строки
    "## Готовые решения\nНе\nприменимо:\nправка одной константы\n",
    "## Готовые решения\n**Не применимо:**\n\nИсправляем только опечатку в заголовке.\n",  # отдельный абзац
    "## Готовые решения\nНе найдено.\n\nЗапросы:\n\n- «python\n  parsing»\n",
    "## Prior art\nnone found — queries: 'python tar parser'\n",
    "## Prior art\nnone found, searched `python tar parser`\n",
    "## Готовые решения\nне найдено, запросы: python tar, git blob index\n",     # без кавычек
    "## Готовые решения\nне найдено «query\n",                                 # забытая кавычка — не повод для отказа
    "## Готовые решения\nhttps://gitlab/team/project\n",                       # внутренний адрес без точки
    "## Готовые решения\nhttp://localhost:3000/lib\n",
    "## Готовые решения\nHTTP://gitlab/team/project\n",
    "## Готовые решения\nhttp://[::1]:3000/lib\n",
    "## Готовые решения\n<https://пример.рф/lib>\n",
    "## Готовые решения\nНе найдено. Запрос: «.NET JSON serializer»\n",
    "## Готовые решения\nне найдено — «--no-verify hook», «_private api»\n",
    "## Prior art\nпусто\n## Scope\nx\n## Готовые решения\nhttps://example.org\n",  # второй раздел
    "## Prior art\n- https://example.org\n---\n## Scope\nx",                  # черта после списка
])
def test_valid_forms_pass(prompt):
    assert hw_run.prior_art_problem(prompt) is None


@pytest.mark.parametrize("prompt", [
    "## Prior art\n  ## Scope\nhttps://example.org\n",                          # ссылка в чужом разделе
    "## Готовые решения\nне найдено «   »\n",                                  # пустой запрос
    "## Готовые решения\n**Не применимо:**\n",                                 # пустая причина
    "## Готовые решения\n[doc](https://)\n",                                   # ссылка без адреса
])
def test_empty_forms_are_refused(prompt):
    assert hw_run.prior_art_problem(prompt) == hw_run.PRIOR_ART_HELP


@pytest.mark.parametrize("tail", ['"' + "а" * 90_000, "«" * 45_000 + "а" * 45_000, "https://" + "a-" * 45_000,
                                  "## Prior art\n" * 6_000, "### Prior art\n" * 6_000, "“" * 45_000 + "а" * 45_000,
                                  "не " * 30_000, "не" + " " * 90_000, "не применимо" + "*" * 90_000])
def test_long_prompt_is_checked_quickly(tail):
    import time
    started = time.perf_counter()
    hw_run.prior_art_problem("## Готовые решения\nне найдено " + tail)
    assert time.perf_counter() - started < 2
