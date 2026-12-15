#!/usr/bin/env python3
"""board_guard.py — сторож публикации досок решений (инструмент Artifact).

Модель угроз: сторож ловит честную ошибку — доску собрали руками, вывод
сборщика правили, забыли capabilities. От агента, который нарочно обходит
сторож, он не защищает.

«Это доска?» решает один байтовый тест: в файле есть подстрока
hw:decision-board или hw-board-send. Тест сознательно ошибается в сторону
запрета: обычный отчёт, где строка упомянута, будет остановлен с просьбой
убрать строку или собрать доску сборщиком (осознанный выбор, см. README).

Распознанная доска обязана начинаться точным байтовым префиксом (его ставит
build_board.py): строка <title>…</title>, необязательная строка
claude:viewport-fit-sides, строка признака, затем <script> без атрибутов с
блоком hw-board-send в точности по шаблону; до конца блока ничего лишнего.
Во всём файле метки hw-board-send:begin/end и признак встречаются ровно по
одному разу. Проверяет одно строгое регулярное выражение (re.fullmatch) по
началу файла плюс точное сравнение блока с шаблоном; html-разбора в стороже
нет. После распознавания доски любое исключение и любая непроверяемость —
отказ (код 2), до распознавания ошибка чтения файла — код 0.

PreToolUse (matcher Artifact): публикация доски без блока, с блоком не по
шаблону или без обеих capabilities (artifact, comments) — отказ с причиной
по-русски в stderr. PostToolUse: после публикации — одна строка-напоминание
поднять ArtifactComments watch и дождаться «auto-replies armed».
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_board import (  # noqa: E402
    BEGIN_PREFIX,
    END,
    MARKER_NAME,
    MARKER_V1,
    OWN_PREFIX,
    TEMPLATE,
    extract_block,
    unwrap_document,
)

REMINDER = ("Доска решений опубликована. Поднимите наблюдение за комментариями: "
            "ArtifactComments watch — и дождитесь строки auto-replies armed, "
            "иначе ответ владельца останется без реакции.")
WARN_LIKE_BOARD = ("board_guard: похоже на доску решений (section[data-q] с радио-кнопками), "
                   "но признака доски нет; соберите страницу "
                   "tools/decision-board/build_board.py, иначе ответы придётся копировать руками")

PATH_KEYS = ("path", "file_path", "filePath", "file", "filename")
SEND = "hw-board-send"

# Префикс доски: строгие строки, script без атрибутов, блок сразу после
# открывающего тега; после блока — остальная страница (.+ с DOTALL).
PREFIX_RE = re.compile(
    r"[ \t\r\n\f]*<title>(?P<title>[^<>\n]+)</title>\n"
    r'(?:<meta name="claude:viewport-fit-sides" content="cover">\n)?'
    + r"(?P<prefix>" + OWN_PREFIX + r")(?P<block>.*?)" + re.escape(END)
    + r"</script>\n.*",
    re.DOTALL,
)

# Похоже на доску, но признака нет: секции вопросов с радио-кнопками — предупреждение.
SECTION_Q = re.compile(r"<section[^>]*\bdata-q\s*=")
RADIO = re.compile(r"""<input[^>]*\btype\s*=\s*["']?radio""", re.IGNORECASE)

REBUILD = "python3 tools/decision-board/build_board.py <файл доски>"
NOT_BOARD_HINT = ("уберите строку hw:decision-board / hw-board-send из обычного отчёта "
                  "или соберите доску заново " + REBUILD)


def deny(reason: str) -> None:
    print(f"board_guard: {reason}", file=sys.stderr)
    sys.exit(2)


def _html_path(tool_input: dict) -> str | None:
    """Путь публикуемого html-файла или None, если это не публикация html."""
    action = str(tool_input.get("action") or "").strip().lower()
    if action not in ("", "publish"):
        return None
    if tool_input.get("asset"):
        return None
    for key in PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.lower().endswith((".html", ".htm")):
            return value
    return None


def _read_html(data: dict) -> tuple[bytes, dict] | None:
    """(сырые байты страницы, tool_input) если инструмент публикует html, иначе None.

    Вход читается один раз и только здесь; ключ tool_input — так его передаёт
    Claude Code. Файл не читается — не доска для сторожа (публикация сама
    сообщит об ошибке), это ещё до распознавания: код 0.
    """
    tool = data.get("tool_name")
    if not isinstance(tool, str) or tool.split(".")[-1].lower() != "artifact":
        return None
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    path = _html_path(tool_input)
    if path is None:
        return None
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    return raw, tool_input


def _is_board(raw: bytes) -> bool:
    """Один байтовый тест: признак доски или метка блока где-то в файле."""
    return MARKER_NAME.encode("utf-8") in raw or SEND.encode("utf-8") in raw


# Freeze the last v1 Artifact template, without shipping a second editable script.
V1_BLOCK_SHA256 = "79ae5dddd8294b92050cc9052bca053d459691caf92fdc3ce367cd4ed369e9cb"


def built_board_problem(raw: bytes, *, legacy_artifact=False) -> str | None:
    """Общая проверка собранной страницы для обоих носителей.

    Любое исключение внутри — тоже отказ: вызывающий код превращает его в deny.
    """
    page = raw.decode("utf-8")  # битая кодировка — непроверяемость, то есть отказ
    for needle, what in (
        (BEGIN_PREFIX, "метка hw-board-send:begin"),
        (END, "метка hw-board-send:end"),
        (MARKER_NAME, "признак hw:decision-board"),
    ):
        found = page.count(needle)
        if found != 1:
            return (f"{what} встречается {found} раз, а должен ровно один; "
                    + NOT_BOARD_HINT)
    match = PREFIX_RE.fullmatch(unwrap_document(page))
    if match is None:
        return ("признак доски решений есть, но страница не начинается со штатного "
                "префикса (title, признак, блок hw-board-send в самом начале файла, "
                "у script нет атрибутов); " + NOT_BOARD_HINT)
    if match.group("prefix").startswith(MARKER_V1):
        if legacy_artifact and hashlib.sha256(match.group("block").encode()).hexdigest() == V1_BLOCK_SHA256:
            return None
        return "нужен штатный блок для этого носителя; пересоберите доску " + REBUILD
    try:
        expected = extract_block(TEMPLATE.read_text(encoding="utf-8"))
    except OSError as e:
        return f"шаблон board-send.js недоступен, доску проверить нельзя: {e}"
    if expected is None:
        return "шаблон board-send.js повреждён (нет пары меток), доску проверить нельзя"
    if match.group("block") != expected:
        return ("блок hw-board-send отличается от шаблона; блок между метками нельзя "
                "править руками — пересоберите доску " + REBUILD)
    return None


def _board_problem(raw: bytes, tool_input: dict) -> str | None:
    if problem := built_board_problem(raw, legacy_artifact=True):
        return problem
    caps = tool_input.get("capabilities")
    keys = (set(caps) if isinstance(caps, dict)
            else {str(k) for k in caps} if isinstance(caps, (list, tuple, set))
            else None)
    if keys is None or not {"artifact", "comments"} <= keys:
        return ("доска публикуется без capability comments: кнопка не сможет отправить "
                "ответы в сессию; передайте в вызове обе capabilities — artifact и comments")
    return None


def pre(data: dict) -> int:
    read = _read_html(data)
    if read is None:
        return 0
    raw, tool_input = read
    if not _is_board(raw):
        page = raw.decode("utf-8", "replace")
        if SECTION_Q.search(page[:8192]) and RADIO.search(page):
            print(WARN_LIKE_BOARD, file=sys.stderr)
        return 0
    # доска распознана: любое исключение и непроверяемость — отказ, не код 0
    try:
        problem = _board_problem(raw, tool_input)
    except Exception as e:
        problem = f"доску не удалось проверить ({e}); пересоберите доску {REBUILD}"
    if problem:
        deny(problem)
    return 0


def post(data: dict) -> int:
    read = _read_html(data)
    if read is None:
        return 0
    raw, _ = read
    if _is_board(raw):
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError as e:
            deny(f"опубликованная доска не читается как utf-8: {e}")
        print(REMINDER)
    return 0


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except Exception:
        return 0
    if not isinstance(data, dict):
        return 0
    mode = "pre"
    if len(sys.argv) > 1 and sys.argv[1].lower() in ("post", "pre"):
        mode = sys.argv[1].lower()
    elif str(data.get("hook_event_name") or "").lower().endswith("posttooluse"):
        mode = "post"
    try:
        return post(data) if mode == "post" else pre(data)
    except Exception as e:  # неожиданный сбой не должен ронять чужие публикации
        print(f"board_guard: пропуск из-за внутренней ошибки: {e}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
