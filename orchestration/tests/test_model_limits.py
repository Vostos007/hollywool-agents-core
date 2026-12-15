"""Хранилище лимитов моделей (orchestration/model_limits.py) — без Jev.

Локальные файлы в tmp_path: без сети, реестров и домов агентов. Наряд
refactor/model-limits-store: контракт вынесенного из jev/dispatch.py кода.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from orchestration import model_limits

REPO = Path(__file__).resolve().parents[2]


def test_mark_then_load_limits_sees_record(tmp_path):
    """(+): mark пишет запись; load_limits читает её по прежнему пути файла."""
    until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    model_limits.mark(tmp_path, "glm-5.3", until)
    data = model_limits.load_limits(tmp_path)
    assert data["glm-5.3"]["until"] == until
    assert (tmp_path / model_limits.LIMITS_RELATIVE).is_file()


def test_unmark_true_then_false(tmp_path):
    """(+): снятие существующего лимита — True, повтор — False, файл пуст."""
    until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    model_limits.mark(tmp_path, "agy", until)
    assert model_limits.unmark(tmp_path, "agy") is True
    assert model_limits.unmark(tmp_path, "agy") is False
    assert model_limits.load_limits(tmp_path) == {}


def test_mark_broken_timestamp_is_value_error(tmp_path):
    """(+): битая метка ISO — ValueError, отметка не записывается."""
    with pytest.raises(ValueError):
        model_limits.mark(tmp_path, "agy", "не-метка-ISO")
    assert model_limits.load_limits(tmp_path) == {}


def test_parallel_limit_writers_keep_every_mark(tmp_path):
    """Гонка записи worker_limits.json: все писатели идут через один замок —
    ни одна отметка не теряется, снятое не возвращается, исключений нет."""
    until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    model_limits.mark(tmp_path, "victim", until)
    errors: list[Exception] = []

    def churn(worker: str) -> None:
        try:
            for _ in range(40):
                model_limits.mark(tmp_path, worker, until)
                model_limits.unmark(tmp_path, "victim")
        except Exception as exc:  # доказательство гонки собираем, не глотаем
            errors.append(exc)

    threads = [threading.Thread(target=churn, args=(f"agent-{i}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    data = model_limits.load_limits(tmp_path)
    assert "victim" not in data
    assert set(data) == {f"agent-{i}" for i in range(4)}


def test_module_does_not_import_jev():
    """Модуль не зависит от Jev: в тексте нет его импорта, и импорт в чистом
    подпроцессе не оставляет orchestration.jev в sys.modules."""
    source = Path(model_limits.__file__).read_text(encoding="utf-8")
    imports = [line for line in source.splitlines()
               if line.startswith(("import ", "from "))]
    assert not any("jev" in line for line in imports)
    code = (
        "import sys; sys.path.insert(0, {root!r}); "
        "import orchestration.model_limits; "
        "jev = [n for n in sys.modules "
        "       if n == 'orchestration.jev' or n.startswith('orchestration.jev.')]; "
        "print(','.join(jev) or 'clean')"
    ).format(root=str(REPO))
    out = subprocess.run([sys.executable, "-c", code],
                         capture_output=True, text=True, cwd=str(REPO))
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "clean"
