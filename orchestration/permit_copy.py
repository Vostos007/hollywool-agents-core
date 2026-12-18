"""Atomically refresh a standalone copy of hw_permit.py for CI runners.

A runner may not have access to the source directory, even via a symlink.
The updater writes the new version beside the target and replaces it in one
operation so concurrent readers see either complete version.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parent / "hw_permit.py"
TARGET = Path.home() / ".local" / "lib" / "hw-permit" / "hw_permit.py"


def sync_permit_copy(source: Path | None = None, target: Path | None = None) -> Path | None:
    """Атомарно скопировать hw_permit.py к раннерам; None — источник не найден.

    Отказ не поднимается наверх: копия — предохранитель, её отсутствие лишь
    уводит потребителя на следующую ступень поиска пути.
    """
    src = SOURCE if source is None else source
    dst = TARGET if target is None else target
    if not src.is_file():
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dst.parent, prefix=".hw_permit.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            out.write(inp.read())
        os.replace(tmp, dst)  # атомарно: читатель видит старую или новую версию целиком
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dst
