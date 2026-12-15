"""Общий код hw-run из просмотрщика этого чекаута (общий мотор tools/hw-run/wrap):
очистка вывода и определитель владельца — одни и те же функции, без второй копии."""

import importlib.util
import sys
from pathlib import Path

_view_path = Path(__file__).resolve().parent / "wrap" / "hw_run_view.py"
_view = sys.modules.get("hw_run_view")
if _view is None or Path(getattr(_view, "__file__", "") or "").resolve() != _view_path:
    _spec = importlib.util.spec_from_file_location("hw_run_view", _view_path)
    if _spec is None or _spec.loader is None:
        raise ImportError(f"Не найден просмотрщик hw-run: {_view_path}")
    _view = importlib.util.module_from_spec(_spec)
    sys.modules["hw_run_view"] = _view
    _spec.loader.exec_module(_view)
ViewError = _view.ViewError
redact = _view.redact
LIMIT_WINDOWS_MAX = _view.LIMIT_WINDOWS_MAX
NO_LIMIT_REPLACEMENT = _view.NO_LIMIT_REPLACEMENT
limit_refusal_message = _view.limit_refusal_message
auto_owner = _view.auto_owner


def clamp_utf8(text: str, limit: int) -> str:
    """Обрезать по байтам без разрыва UTF-8."""
    if limit <= 0 or not isinstance(text, str) or not text:
        return ""
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
