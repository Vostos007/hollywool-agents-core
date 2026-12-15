"""Формула дом permit для ЧИТАТЕЛЕЙ журналов — без побочных эффектов импорта.

hw_permit разбирает лимиты и пороги на импорте (плохой HW_PERMIT_SLOTS_TESTS —
ValueError) и обязан оставаться одним файлом: permit_copy.py копирует его к
раннерам GitHub поодиночке, без соседей. Читателю (hw-run stats) нужен только
путь waits.jsonl, поэтому формула дом permit живёт здесь и пинится тестом на
равенство с hw_permit.SLOT_DIR (возврат 1 Codex: дом учётной записи, а не
$HOME — иначе stats читает не тот каталог; возврат 2 Codex: сломанный env
лимитов не должен ронять stats).

env читается в момент вызова, как у scores_path в hw_scores.
"""
from __future__ import annotations

import os
import pwd
from pathlib import Path


def _host_home() -> Path:
    """Дом учётной записи для общего состояния хоста — не `$HOME` (PR #229, P1)."""
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:  # uid без записи в passwd — прежнее поведение
        return Path.home()


def slot_dir() -> Path:
    """Каталог общих файлов permit: ${HW_PERMIT_DIR:-дом учётной записи}/.local/state/hw-permit."""
    return Path(os.environ.get("HW_PERMIT_DIR")
                or _host_home() / ".local" / "state" / "hw-permit")
