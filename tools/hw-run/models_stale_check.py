#!/usr/bin/env python3
"""Собрать локальные каталоги и напечатать сводку устаревания."""
from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import time
from pathlib import Path

from check_roster_live import COMMANDS, catalog_ids, read_codex_cache_refreshed, run_catalog
from models_stale import (
    _dated_block_lines, lane_report, read_codex_cache, read_state, roster_entries,
    stale_report, write_stale_json,
)


# Только строка самой программы: обёртка может напечатать свою версию раньше.
CODEX_CLI_VERSION = re.compile(r"^codex-cli ([0-9]+\.[0-9]+\.[0-9]+)(?=\s|$)", re.MULTILINE)


def _collect_codex() -> tuple[set[str] | None, dict]:
    output, failure = run_catalog(["codex", "--version"])
    found = CODEX_CLI_VERSION.findall(output)
    version = found[0] if len(found) == 1 else None  # ноль или несколько строк — версия не прочитана
    cache = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "models_cache.json"
    ids, metadata = read_codex_cache_refreshed(read_codex_cache, cache, version)
    if failure:
        metadata["reason"] = failure
    return ids, metadata


def _collect_catalogs() -> tuple[dict[str, set[str]], dict[str, dict]]:
    catalogs, metadata = {}, {}
    for cli, argv in COMMANDS.items():
        output, failure = run_catalog(argv)
        if failure:
            metadata[cli] = {"reason": failure}
        else:
            catalogs[cli] = catalog_ids(cli, output)
    ids, metadata["codex"] = _collect_codex()
    if ids is not None:
        catalogs["codex"] = ids
    return catalogs, metadata


def _check(path: Path | None) -> tuple[int, list[str]]:
    catalogs, metadata = _collect_catalogs()
    entries = roster_entries()
    try:
        report = stale_report(entries, catalogs)
    except ValueError:
        return 1, ["модели: отчёт не составлен (report_failed)"]
    lanes = lane_report(entries, catalogs, catalog_metadata=metadata)
    moment = time.time()
    with tempfile.TemporaryDirectory() as directory:
        # Сводка строится из своей закрытой копии, а не из PATH: файл по PATH
        # может заменить кто-то другой между записью и чтением.
        own = Path(directory) / "models_stale.json"
        try:
            write_stale_json(own, report, lanes=lanes, catalog_metadata=metadata, now=moment)
            data = read_state(own)
            if path is not None:
                write_stale_json(path, report, lanes=lanes, catalog_metadata=metadata, now=moment)
        except (ValueError, OSError) as exc:
            return 1, [f"модели: отчёт не записан ({type(exc).__name__})"]
        # Строки из прочитанной копии напрямую: сбой форматирования доходит до main как код 1,
        # а не превращается в строку «сбой блока» при коде 0.
        return 0, _dated_block_lines(data, moment)


def _emit(lines: list[str]) -> bool:
    if sys.stdout is None:  # канал вывода закрыт ещё до запуска
        return False
    try:
        for line in lines:
            print(line, flush=True)
    except (BrokenPipeError, OSError, UnicodeEncodeError):
        if __name__ == "__main__":
            # Не повторять ошибку при финальном сбросе буфера Python.
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", type=Path, metavar="PATH")
    args = parser.parse_args(argv)
    try:
        code, lines = _check(args.write)
    except Exception as exc:  # roster, временный каталог и прочее: только имя класса, без путей
        code, lines = 1, [f"модели: отчёт не составлен ({type(exc).__name__})"]
    return code if _emit(lines) else 1

if __name__ == "__main__":
    sys.exit(main())
