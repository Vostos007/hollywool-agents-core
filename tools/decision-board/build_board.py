#!/usr/bin/env python3
"""build_board.py — собрать страницу доски решений со штатным блоком отправки.

Один источник скрипта — tools/decision-board/board-send.js между метками
hw-board-send:begin/end (форк запрещён, правки только в шаблоне с новой
версией метки). Сборщик берёт исходник — первая строка <title>…</title>,
необязательная строка fit-sides, дальше тело (style, main, #ans и пр.) —
и сам ставит префикс доски в начало файла:

    <title>ЗАГОЛОВОК</title>
    <meta name="claude:viewport-fit-sides" content="cover">   (необязательно)
    <meta name="hw:decision-board" content="v2">
    <script>…блок шаблона hw-board-send…</script>
    …тело исходника без изменений…

Именно этот вид проверяет board_guard.py одним строгим регулярным
выражением: html-разбора нет ни у сборщика, ни у сторожа. Повторная сборка
уже собранной страницы даёт тот же байтовый результат (собственный префикс
снимается и ставится заново, правленый блок заменяется свежим шаблоном).
Если в теле исходника уже есть метки hw-board-send или признак доски,
сборщик отказывается, а не дублирует их.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

DIR = Path(__file__).resolve().parent
TEMPLATE = DIR / "board-send.js"

BEGIN_PREFIX = "/* hw-board-send:begin"
BEGIN = BEGIN_PREFIX + " v2 */"
BEGIN_V1 = BEGIN_PREFIX + " v1 */"
END = "/* hw-board-send:end */"
MARKER_NAME = "hw:decision-board"
TITLE_RE = re.compile(r"[ \t\r\n\f]*<title>([^<>\n]+)</title>\n")
FIT_LINE = '<meta name="claude:viewport-fit-sides" content="cover">\n'
MARKER_V1 = '<meta name="hw:decision-board" content="v1">\n'
MARKER_LINE = '<meta name="hw:decision-board" content="v2">\n'
# Версия в признаке и в начале script должна совпасть.
OWN_PREFIX = '(?:' + '|'.join(
    re.escape(line + "<script>" + begin)
    for line, begin in ((MARKER_LINE, BEGIN), (MARKER_V1, BEGIN_V1))
) + ')'
OWN_PREFIX_RE = re.compile(OWN_PREFIX + r".*?" + re.escape(END) + r"</script>\n", re.DOTALL)


# Точная обёртка doc(); CSS не может содержать другой тег или закрыть style.
WRAPPER_RE = re.compile(
    r'<!doctype html><html><head><meta charset=utf8><meta name=viewport '
    r'content="width=device-width,initial-scale=1,viewport-fit=cover"><style>'
    r'(?:(?!(?i:</?script\b|</style\s*>)).)*</style></head><body>',
    re.DOTALL,
)


def unwrap_document(page: str) -> str:
    """Снять только штатную обёртку публикации, иначе оставить вход без изменений."""
    wrapper = WRAPPER_RE.match(page)
    if wrapper is None:
        return page
    body = page[wrapper.end():]
    return re.sub(r'(?:</body>)?(?:</html>)?[ \t\r\n\f]*\Z', '', body)


def extract_block(text: str) -> str | None:
    """Текст строго между метками (без самих меток); None — меток нет или непарные."""
    i = text.find(BEGIN)
    if i < 0:
        return None
    j = text.find(END, i + len(BEGIN))
    if j < 0:
        return None
    return text[i + len(BEGIN):j]


def template_block() -> str:
    """Блок шаблона; отказ с причиной, если шаблон повреждён."""
    try:
        text = TEMPLATE.read_text(encoding="utf-8")
    except OSError as e:
        raise SystemExit(f"build_board: шаблон {TEMPLATE.name} не читается: {e}")
    block = extract_block(text)
    if block is None or text.count(BEGIN) != 1 or text.count(END) != 1:
        raise SystemExit(f"build_board: в шаблоне {TEMPLATE.name} нет пары меток hw-board-send")
    return block


def build(page: str, block: str) -> str:
    """Собрать страницу: заголовок и тело исходника плюс префикс со свежим блоком.

    Уже собранная страница (с собственным префиксом сборщика) пересобирается
    в тот же байтовый результат. Чужие метки или признак в теле — отказ:
    сборщик не дублирует их и не лечит чужую вставку в теле.
    """
    page = unwrap_document(page)
    m = TITLE_RE.match(page)
    if not m:
        raise SystemExit(
            "build_board: исходник обязан начинаться со строки <title>…</title> "
            "(текст заголовка без < и >)"
        )
    head, rest = m.group(0), page[m.end():]
    fit = ""
    if rest.startswith(FIT_LINE):
        fit, rest = FIT_LINE, rest[len(FIT_LINE):]
    if rest.startswith((MARKER_LINE, MARKER_V1)):
        own = OWN_PREFIX_RE.match(rest)
        if own is None:
            raise SystemExit(
                "build_board: признак доски есть, но сразу после него нет штатного "
                "блока hw-board-send; соберите из чистого исходника"
            )
        rest = rest[own.end():]
    for needle, what in (
        (BEGIN_PREFIX, "метка hw-board-send:begin"),
        (END, "метка hw-board-send:end"),
        (MARKER_NAME, "признак hw:decision-board"),
    ):
        if needle in rest:
            raise SystemExit(
                f"build_board: в теле исходника уже есть {what}; сборщик не дублирует — "
                "уберите её или соберите из чистого исходника"
            )
    return (head + fit + MARKER_LINE
            + "<script>" + BEGIN + block + END + "</script>\n" + rest)


def write_board(path: Path, page: str) -> None:
    path = path.resolve()
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as out:
            name = out.name
            out.write(page)
            out.flush()
            os.fsync(out.fileno())
        if path.exists():
            Path(name).chmod(stat.S_IMODE(path.stat().st_mode))
        os.replace(name, path)
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Собрать доску решений со штатным блоком отправки в начале страницы")
    parser.add_argument("html", help="исходник доски: <title>…</title>, необязательная "
                                     "строка fit-sides, дальше тело страницы")
    parser.add_argument("-o", "--out", help="записать в другой файл (по умолчанию на месте)")
    args = parser.parse_args(argv)

    src = Path(args.html)
    try:
        page = src.read_text(encoding="utf-8")
    except OSError as e:
        raise SystemExit(f"build_board: {src} не читается: {e}")
    block = template_block()
    built = build(page, block)
    out = Path(args.out) if args.out else src
    try:
        write_board(out, built)
    except OSError as e:
        raise SystemExit(f"build_board: {out} не записывается: {e}")
    sha = hashlib.sha256(block.encode("utf-8")).hexdigest()[:12]
    print(f"build_board: блок hw-board-send (sha256 {sha}…) поставлен в начало -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
