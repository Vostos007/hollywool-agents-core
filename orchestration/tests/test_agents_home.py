"""Лестница дома hollywool-agents (наряд jev-one-source): AGENTS_HOME приоритетнее
ссылки bootstrap, ссылка приоритетнее запаса; запас выбирается с предупреждением,
пустая лестница — None. Мутация порядка кандидатов валит эти тесты."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from orchestration import agents_home


def _fake_home(tmp_path: Path, monkeypatch, link: Path | None = None,
               fallback: Path | None = None, env: str | None = None) -> None:
    monkeypatch.delenv("AGENTS_HOME", raising=False)
    if env is not None:
        monkeypatch.setenv("AGENTS_HOME", env)
    monkeypatch.setattr(agents_home, "LINK", str(link) if link else str(tmp_path / "нет-ссылки"))
    monkeypatch.setattr(agents_home, "FALLBACK",
                        str(fallback) if fallback else str(tmp_path / "нет-запаса"))


def test_env_beats_link_and_fallback(tmp_path, monkeypatch):
    env_home = tmp_path / "env-home"
    link_home = tmp_path / "link-home"
    fallback_home = tmp_path / "fallback-home"
    for home in (env_home, link_home, fallback_home):
        (home / "orchestration").mkdir(parents=True)
        (home / "orchestration" / "rules.py").write_text("R", encoding="utf-8")
    link = tmp_path / "config-home"
    link.symlink_to(link_home)
    _fake_home(tmp_path, monkeypatch, link=link, fallback=fallback_home, env=str(env_home))
    assert agents_home.resolve("orchestration/rules.py") == env_home


def test_link_beats_fallback_without_env(tmp_path, monkeypatch):
    link_home = tmp_path / "link-home"
    (link_home / "orchestration").mkdir(parents=True)
    (link_home / "orchestration" / "rules.py").write_text("R", encoding="utf-8")
    fallback_home = tmp_path / "fallback-home"
    (fallback_home / "orchestration").mkdir(parents=True)
    (fallback_home / "orchestration" / "rules.py").write_text("R", encoding="utf-8")
    link = tmp_path / "config-home"
    link.symlink_to(link_home)
    _fake_home(tmp_path, monkeypatch, link=link, fallback=fallback_home)
    assert agents_home.resolve("orchestration/rules.py") == link


def test_fallback_is_taken_with_warning(tmp_path, monkeypatch, capsys):
    fallback_home = tmp_path / "fallback-home"
    (fallback_home / "orchestration").mkdir(parents=True)
    (fallback_home / "orchestration" / "rules.py").write_text("R", encoding="utf-8")
    _fake_home(tmp_path, monkeypatch, fallback=fallback_home)
    assert agents_home.resolve("orchestration/rules.py") == fallback_home
    assert "основной чекаут, не исполняющая копия" in capsys.readouterr().err


def test_empty_ladder_is_none(tmp_path, monkeypatch):
    _fake_home(tmp_path, monkeypatch)
    assert agents_home.resolve("orchestration/rules.py") is None


# --- live_home: отметка живой папки (наряд 29.10, hw-home) -------------------

def _marker(home: Path) -> Path:
    return home / ".config" / "hollywool-agents" / "home"


def _checkout(path: Path) -> Path:
    (path / "orchestration").mkdir(parents=True)
    (path / ".git").mkdir()
    return path


def test_live_home_returns_marker_target(tmp_path):
    target = _checkout(tmp_path / "agents-a")
    marker = _marker(tmp_path)
    marker.parent.mkdir(parents=True)
    marker.symlink_to(target)
    assert agents_home.live_home(tmp_path) == target


def test_live_home_without_marker_names_it(tmp_path):
    with pytest.raises(agents_home.LiveHomeError, match="нет отметки"):
        agents_home.live_home(tmp_path)


def test_live_home_broken_marker(tmp_path):
    marker = _marker(tmp_path)
    marker.parent.mkdir(parents=True)
    marker.symlink_to(tmp_path / "нет-такого")
    with pytest.raises(agents_home.LiveHomeError, match="битая"):
        agents_home.live_home(tmp_path)


def test_live_home_marker_not_symlink(tmp_path):
    marker = _marker(tmp_path)
    marker.parent.mkdir(parents=True)
    marker.mkdir()
    with pytest.raises(agents_home.LiveHomeError, match="не симлинк"):
        agents_home.live_home(tmp_path)


def test_live_home_target_without_git_is_not_checkout(tmp_path):
    plain = tmp_path / "не-чекаут"
    plain.mkdir()
    marker = _marker(tmp_path)
    marker.parent.mkdir(parents=True)
    marker.symlink_to(plain)
    with pytest.raises(agents_home.LiveHomeError, match="не в чекаут hollywool-agents"):
        agents_home.live_home(tmp_path)


def test_live_home_target_without_orchestration_is_not_checkout(tmp_path):
    half = tmp_path / "получекаут"
    (half / ".git").mkdir(parents=True)
    marker = _marker(tmp_path)
    marker.parent.mkdir(parents=True)
    marker.symlink_to(half)
    with pytest.raises(agents_home.LiveHomeError, match="не в чекаут hollywool-agents"):
        agents_home.live_home(tmp_path)


# --- адрес отметки: промежуточные симлинки только свои (безопасность) ---------


def _full_checkout(path: Path) -> Path:
    """Чекаут, который принимает _ensure_our_checkout: входы обычными файлами."""
    _checkout(path)
    (path / "bin").mkdir()
    (path / "bin" / "hw-update").write_text("#!/bin/sh\n", encoding="utf-8")
    (path / "orchestration" / "agents_home.py").write_text("# fixture\n", encoding="utf-8")
    return path


def _foreign_lstat(foreign: Path, uid: int = 12345):
    """_lstat с чужим владельцем на одном пути: чужой uid в тестах не создать."""
    def fake(target, *args, **kwargs):
        info = os.lstat(target)
        if Path(target) == foreign:
            return os.stat_result((info.st_mode, info.st_ino, info.st_dev, info.st_nlink,
                                   uid, info.st_gid, info.st_size,
                                   info.st_atime, info.st_mtime, info.st_ctime))
        return info
    return fake


def test_live_home_refuses_foreign_intermediate_symlink(tmp_path, monkeypatch):
    target = _checkout(tmp_path / "agents-a")
    fake_config = tmp_path / "чужой-config"
    fake_config.mkdir()
    config_link = tmp_path / ".config"
    config_link.symlink_to(fake_config)
    (fake_config / "hollywool-agents").mkdir()
    (fake_config / "hollywool-agents" / "home").symlink_to(target)
    monkeypatch.setattr(agents_home, "_lstat", _foreign_lstat(config_link))
    with pytest.raises(agents_home.LiveHomeError, match="недоверенный адрес отметки"):
        agents_home.live_home(tmp_path)


def test_live_home_accepts_own_intermediate_symlink(tmp_path):
    target = _checkout(tmp_path / "agents-a")
    own_config = tmp_path / "мой-config"
    own_config.mkdir()
    own_config.chmod(0o700)
    marker_dir = own_config / "hollywool-agents"
    marker_dir.mkdir()
    marker_dir.chmod(0o700)
    config_link = tmp_path / ".config"
    config_link.symlink_to(own_config)
    (marker_dir / "home").symlink_to(target)
    assert agents_home.live_home(tmp_path) == target


def test_set_refuses_foreign_intermediate_symlink(tmp_path, monkeypatch):
    target = _full_checkout(tmp_path / "agents-a")
    fake_config = tmp_path / "чужой-config"
    fake_config.mkdir()
    config_link = tmp_path / ".config"
    config_link.symlink_to(fake_config)
    monkeypatch.setattr(agents_home, "_lstat", _foreign_lstat(config_link))
    with pytest.raises(agents_home.LiveHomeError, match="недоверенный адрес отметки"):
        agents_home.set_live(tmp_path, target)
    assert not (config_link / "hollywool-agents").exists()  # отметка не ставилась


def test_refuses_foreign_symlink_inside_target_chain(tmp_path, monkeypatch):
    target = _full_checkout(tmp_path / "agents-a")
    config = tmp_path / "config"
    marker_dir = config / "hollywool-agents"
    marker_dir.mkdir(parents=True)
    (marker_dir / "home").symlink_to(target)
    switch = tmp_path / "switch"
    switch.symlink_to(config)
    (tmp_path / ".config").symlink_to(switch)
    monkeypatch.setattr(agents_home, "_lstat", _foreign_lstat(switch))
    with pytest.raises(agents_home.LiveHomeError, match="недоверенный адрес отметки"):
        agents_home.live_home(tmp_path)
    with pytest.raises(agents_home.LiveHomeError, match="недоверенный адрес отметки"):
        agents_home.set_live(tmp_path, target)


@pytest.mark.parametrize("problem", ["foreign", "group", "other"])
def test_refuses_untrusted_directory_ancestor(tmp_path, monkeypatch, problem):
    target = _full_checkout(tmp_path / "agents-a")
    ancestor = tmp_path / "config"
    marker_dir = ancestor / "hollywool-agents"
    marker_dir.mkdir(parents=True)
    (marker_dir / "home").symlink_to(target)
    (tmp_path / ".config").symlink_to(ancestor)
    if problem == "foreign":
        monkeypatch.setattr(agents_home, "_lstat", _foreign_lstat(ancestor))
    else:
        ancestor.chmod(0o720 if problem == "group" else 0o702)
    with pytest.raises(agents_home.LiveHomeError, match="недоверенный адрес отметки"):
        agents_home.live_home(tmp_path)
    with pytest.raises(agents_home.LiveHomeError, match="недоверенный адрес отметки"):
        agents_home.set_live(tmp_path, target)


def test_set_accepts_own_symlink_chain(tmp_path):
    target = _full_checkout(tmp_path / "agents-a")
    config = tmp_path / "config"
    marker_dir = config / "hollywool-agents"
    marker_dir.mkdir(parents=True, mode=0o700)
    config.chmod(0o700)
    (tmp_path / "switch").symlink_to("config")
    (tmp_path / ".config").symlink_to("switch")
    agents_home.set_live(tmp_path, target)
    assert (marker_dir / "home").is_symlink()
    assert agents_home.live_home(tmp_path) == target


def test_set_writes_to_open_directory_after_path_swap(tmp_path, monkeypatch):
    target = _full_checkout(tmp_path / "agents-a")
    marker_dir = _marker(tmp_path).parent
    marker_dir.mkdir(parents=True)
    moved = marker_dir.with_name("moved")
    original_symlink = os.symlink

    def swap_then_symlink(src, dst, *, dir_fd):
        marker_dir.rename(moved)
        marker_dir.mkdir()
        original_symlink(src, dst, dir_fd=dir_fd)

    monkeypatch.setattr(agents_home.os, "symlink", swap_then_symlink)
    agents_home.set_live(tmp_path, target)
    assert (moved / "home").is_symlink()
    assert not (marker_dir / "home").exists()


def test_refuses_symlink_loop(tmp_path):
    (tmp_path / ".config").symlink_to(".config")
    with pytest.raises(agents_home.LiveHomeError, match="слишком много симлинков"):
        agents_home.live_home(tmp_path)
