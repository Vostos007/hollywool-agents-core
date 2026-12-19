"""Сторож документации (#680): вызов `task` обёртки codex-companion в документах — только
с брифом файлом (`task --prompt-file <файл брифа>`). Бриф текстом аргументом обёртка
разбирала как аргументы и принимала слово из текста за имя файла (ENOENT …/and).
Как прочие тесты документации: читает файлы репозитория, ничего не запускает."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Вызов task обёртки: `…/codex-companion[.mjs] task …` — на той же строке, что и запуск.
CALL_RE = re.compile(r"codex-companion(?:\.mjs)?['\"`]?\s+task\b", re.IGNORECASE)

# Снимки апстрима (tools/codex-companion-…): их тексты — данные с закреплёнными SHA, не наша
# документация; их содержимое не правится и сторожем не проверяется.
VENDORED = "codex-companion-"

TEXT_SUFFIXES = {".md", ".txt"}


def documents() -> list[Path]:
    """Текстовые документы репозитория: docs/, install/, ops/, tools/ (без снимков апстрима)
    и markdown в корне."""
    files: list[Path] = []
    for root in ("docs", "install", "ops", "tools"):
        files += [p for p in (ROOT / root).rglob("*")
                  if p.is_file() and VENDORED not in p.parts
                  and (p.suffix.lower() in TEXT_SUFFIXES or not p.suffix)]
    files += [p for p in ROOT.glob("*.md")]
    return sorted(set(files))


def test_documents_exist():
    """Сторож не должен проходить на пустом списке: документы в репозитории есть."""
    files = documents()
    assert len(files) >= 10


def test_call_pattern_fires_on_a_text_brief_and_not_on_prose():
    """Негативный контроль: шаблон ловит вызов с брифом текстом и не ловит прозу."""
    assert CALL_RE.search('node scripts/codex-companion.mjs task "проверь ветку"')
    assert CALL_RE.search('codex-companion task --write проверь')
    assert not CALL_RE.search('ревью Codex идёт через codex:codex-rescue')
    assert not CALL_RE.search('codex-companion.mjs не найден в кэше плагина')


@pytest.mark.parametrize("path", documents(), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_companion_task_call_passes_the_brief_by_file(path: Path):
    """Каждая строка с вызовом `codex-companion … task` несёт --prompt-file: бриф идёт
    файлом, не текстом аргумента."""
    for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if CALL_RE.search(line) and "--prompt-file" not in line:
            pytest.fail(f"вызов companion task без --prompt-file (бриф передавай файлом): "
                        f"{line.strip()}")
