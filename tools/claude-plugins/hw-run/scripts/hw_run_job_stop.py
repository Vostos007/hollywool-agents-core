#!/usr/bin/env python3
"""Вход плагина Claude Code (хук SubagentStop: наблюдатель hw-run-job не бросает ожидание); реализация — общий мотор tools/hw-run/wrap/hw_run_stop.py.

Слой только находит мотор, регистрирует его под каноническим именем и переэкспортирует
его объекты (PEP 562): у плагина, ядра hw-run и остальных входов одна ViewError и одна
redact(), второй копии логики здесь нет. CLI (__main__) уходит туда же.
"""

import importlib.util
import shutil
import sys
from pathlib import Path

_NAME = "hw_run_stop"


def _wrap_dir() -> Path:
    """Каталог мотора: рядом в чекауте (tools/hw-run/wrap), иначе у hw-run из PATH —
    копия плагина в кэше Claude лежит вне чекаута; так же roster.yaml ищет hw_run_state."""
    beside = Path(__file__).resolve().parents[3] / "hw-run" / "wrap"
    if beside.is_dir():
        return beside
    launcher = shutil.which("hw-run")
    if launcher is None:
        raise ImportError("мотор hw-run (tools/hw-run/wrap) не найден: вход плагина лежит "
                          "вне чекаута, а hw-run нет в PATH")
    return Path(launcher).resolve().parents[1] / "tools" / "hw-run" / "wrap"


def _load(name: str):
    """Модуль мотора под каноническим именем: под ним всегда файл из wrap (не этот
    вход и не копия), иначе классы ошибок и redact у читателей разошлись бы."""
    path = (_wrap_dir() / (name + ".py")).resolve()
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    module = sys.modules.get(name)
    if module is None or Path(getattr(module, "__file__", "") or "").resolve() != path:
        if not path.is_file():
            raise ImportError("мотор hw-run (tools/hw-run/wrap) не найден: " + str(path))
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return module


try:
    _real = _load(_NAME)
except Exception:  # noqa: BLE001 — отсутствие или ошибка мотора не блокирует остановку
    if __name__ == "__main__":
        sys.exit(0)
    raise


def __getattr__(name: str):
    return getattr(_real, name)


if __name__ == "__main__":
    sys.exit(_real.main())
