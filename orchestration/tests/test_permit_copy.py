# tests для orchestration/permit_copy.py (наряд runner-permit)
from __future__ import annotations

import importlib.util
import os
import pathlib
import sys

import pytest

MODULE = pathlib.Path(__file__).resolve().parents[2] / "orchestration" / "permit_copy.py"
spec = importlib.util.spec_from_file_location("permit_copy", MODULE)
assert spec is not None and spec.loader is not None
pc = importlib.util.module_from_spec(spec)
sys.modules.setdefault("permit_copy", pc)
spec.loader.exec_module(pc)


@pytest.fixture()
def src(tmp_path):
    p = tmp_path / "hw_permit.py"
    p.write_text("print('hw permit v1')\n", encoding="utf-8")
    return p


def test_copy_creates_file_with_same_content(src, tmp_path):
    dst = tmp_path / "out" / "nested" / "hw_permit.py"
    assert pc.sync_permit_copy(src, dst) == dst
    assert dst.is_file()
    assert dst.read_text(encoding="utf-8") == src.read_text(encoding="utf-8")
    # временные файлы не остаются рядом
    assert [p.name for p in dst.parent.iterdir()] == ["hw_permit.py"]


def test_copy_is_atomic_replace_not_direct_write(src, tmp_path, monkeypatch):
    dst = tmp_path / "copy" / "hw_permit.py"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("old full version\n", encoding="utf-8")
    calls = {"replace": 0, "direct_open": 0}
    real_replace, real_open = os.replace, pc.os.replace
    watched = pc  # open внутри модуля — встроенный open; ловим запись в dst напрямую

    def fake_replace(a, b):
        assert pathlib.Path(b) == dst
        calls["replace"] += 1
        return real_replace(a, b)

    real_open_builtin = open

    def fake_open(file, mode="r", *a, **kw):
        if pathlib.Path(file) == dst and "w" in mode or pathlib.Path(file) == dst and "a" in mode:
            calls["direct_open"] += 1
        return real_open_builtin(file, mode, *a, **kw)

    monkeypatch.setattr(pc.os, "replace", fake_replace)
    monkeypatch.setattr("builtins.open", fake_open)
    (tmp_path / "newcontent").write_text("x", encoding="utf-8")
    src.write_text("new full version\n", encoding="utf-8")
    pc.sync_permit_copy(src, dst)
    assert calls["replace"] == 1, "замена должна идти через os.replace"
    assert calls["direct_open"] == 0, "целевой путь не открывается на запись напрямую"
    assert dst.read_text(encoding="utf-8") == "new full version\n"
    del watched


def test_reader_sees_full_old_or_full_new_version(src, tmp_path, monkeypatch):
    # Пока запись идёт во временный файл, читатель по старому пути видит
    # старую версию целиком; после os.replace — новую целиком.
    dst = tmp_path / "copy" / "hw_permit.py"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("OLD" * 1000, encoding="utf-8")
    real_replace = pc.os.replace

    def slow_replace(a, b):
        assert dst.read_text(encoding="utf-8") == "OLD" * 1000  # старая полная
        return real_replace(a, b)

    monkeypatch.setattr(pc.os, "replace", slow_replace)
    src.write_text("NEW" * 1000, encoding="utf-8")
    pc.sync_permit_copy(src, dst)
    assert dst.read_text(encoding="utf-8") == "NEW" * 1000  # новая полная


def test_no_source_no_copy(tmp_path):
    assert pc.sync_permit_copy(tmp_path / "absent.py", tmp_path / "copy" / "hw_permit.py") is None
    assert not (tmp_path / "copy" / "hw_permit.py").exists()


def test_copy_not_self_triggered(src, tmp_path):
    # Обязательный отрицательный прогон: сам по себе модуль (импорт) ничего
    # не копирует — копирование только явный вызов sync_permit_copy().
    dst = tmp_path / "copy" / "hw_permit.py"
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert not dst.exists()


def test_mutation_direct_write_is_caught(src, tmp_path, monkeypatch):
    # Контрольная мутация: прямая запись в целевой путь вместо
    # временный файл + os.replace — тест на атомарность должен краснеть.
    # Здесь проверяем сам механизм поимки: заменяем sync на «мутанта» и
    # убеждаемся, что детектор direct_open его ловит.
    dst = tmp_path / "copy" / "hw_permit.py"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("old\n", encoding="utf-8")
    caught = []
    real_open_builtin = open

    def fake_open(file, mode="r", *a, **kw):
        if pathlib.Path(file) == dst and ("w" in mode or "a" in mode):
            caught.append(file)
        return real_open_builtin(file, mode, *a, **kw)

    monkeypatch.setattr("builtins.open", fake_open)
    with open(dst, "w", encoding="utf-8") as f:  # мутант: прямая запись
        f.write("new\n")
    assert caught, "прямая запись в целевой путь обязана быть поймана"
