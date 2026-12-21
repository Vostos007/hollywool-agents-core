#!/usr/bin/env python3
"""Лестница дома hollywool-agents (наряд jev-one-source): один рабочий источник
кода Jev для всех потребителей. Кандидаты в порядке приоритета: переменная
AGENTS_HOME, ссылка bootstrap `~/.config/hollywool-agents/home` (ставится на
исполняющую копию), запас `~/Dev/hollywool-agents` (основной чекаут — с
предупреждением). Одно место для relay, шимов и проверок; keyed.py не касается.

Наряд 29.10: отметка — единственный источник истины о живой папке. live_home()
читает её строго (симлинк на каталог с .git и orchestration/), hw-home (CLI
этого модуля) показывает расхождения ссылок и хуков и переставляет отметку.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import stat
import sys
from pathlib import Path

LINK = "~/.config/hollywool-agents/home"
FALLBACK = "~/Dev/hollywool-agents"
FALLBACK_WARNING = "дом agents — основной чекаут, не исполняющая копия"

SETTINGS_LIMIT = 1024 * 1024

_MAP_ENTRY_RE = re.compile(r'^\s*"([^"]+)"', re.MULTILINE)


class LiveHomeError(Exception):
    """Отметка живой папки отсутствует, битая или ведёт не в чекаут."""


def candidates() -> list[Path]:
    env = os.environ.get("AGENTS_HOME")
    return [Path(p).expanduser() for p in ((env,) if env else ()) + (LINK, FALLBACK)]


def resolve(marker: str = "orchestration") -> Path | None:
    """Первый кандидат, где существует marker (путь внутри дома); запас
    выбирается с предупреждением в stderr. Никто не годен — None."""
    for candidate in candidates():
        if (candidate / marker).exists():
            if candidate == Path(FALLBACK).expanduser():
                print(FALLBACK_WARNING, file=sys.stderr)
            return candidate
    return None


def marker_path(home: Path) -> Path:
    return Path(home) / ".config" / "hollywool-agents" / "home"


def is_checkout(path: Path) -> bool:
    return (path / ".git").exists() and (path / "orchestration").is_dir()


def live_home(home: Path) -> Path:
    """Живая папка по отметке: симлинк на каталог с .git и orchestration/.

    Иначе LiveHomeError с причиной: «нет отметки», «отметка битая»,
    «отметка ведёт не в чекаут hollywool-agents»."""
    marker = marker_path(home)
    try:
        marker = _trusted_marker_address(marker) / marker.name
    except FileNotFoundError:
        raise LiveHomeError(f"нет отметки: {marker}") from None
    if not marker.is_symlink():
        if marker.exists():
            raise LiveHomeError(f"отметка битая: {marker} есть, но не симлинк")
        raise LiveHomeError(f"нет отметки: {marker}")
    target = marker.resolve()
    if not target.is_dir():
        raise LiveHomeError(f"отметка битая: {marker} -> {os.readlink(marker)} (цели нет)")
    if not is_checkout(target):
        raise LiveHomeError("отметка ведёт не в чекаут hollywool-agents: "
                            f"{marker} -> {target} (нет .git или orchestration/)")
    return target


def _trusted_path(path: Path) -> Path:
    """Разрешить симлинки и проверить каждый компонент: владелец — текущий
    пользователь или root, записи для группы и остальных нет (каталог root со
    sticky-битом вроде /tmp разрешён). Возвращает разрешённый путь."""
    resolved = Path(os.path.realpath(path))
    for part in (resolved, *resolved.parents):
        try:
            info = part.lstat()
        except OSError as error:
            raise LiveHomeError(
                f"недоверенный путь: {part} не читается ({error.strerror or error})") from error
        if not stat.S_ISDIR(info.st_mode):
            raise LiveHomeError(f"недоверенный путь: {part} не каталог")
        if info.st_uid not in (0, os.getuid()):
            raise LiveHomeError(f"недоверенный путь: {part} принадлежит не мне и не root")
        if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
            raise LiveHomeError(f"недоверенный путь: {part} доступен на запись чужим")
    return resolved


def _make_private_dir(path: Path) -> None:
    """Создать недостающие компоненты с правами 0700 и проверить весь путь."""
    missing = []
    current = path
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        current = current.parent
    _trusted_path(current)
    for part in reversed(missing):
        part.mkdir(mode=0o700)
    _trusted_path(path)


def _lstat(path: Path) -> os.stat_result:
    """Атрибуты без разрешения симлинков (обёртка os.lstat — шов для тестов)."""
    return os.lstat(path)


def _trusted_marker_address(marker: Path) -> Path:
    """Раскрыть и проверить каждый компонент адреса каталога отметки."""
    resolved = Path("/")
    path = marker.parent
    if not path.is_absolute():
        path = Path.cwd() / path
    pending = ["/"] + str(path).split("/")
    links = 0
    while pending:
        name = pending.pop(0)
        if name in ("", "."):
            continue
        if name == "..":
            resolved = resolved.parent
            continue
        part = resolved if name == "/" else resolved / name
        try:
            info = _lstat(part)
            if info.st_uid not in (0, os.getuid()):
                raise LiveHomeError(f"недоверенный адрес отметки: {part} — чужой владелец")
            if stat.S_ISLNK(info.st_mode):
                links += 1
                if links > 40:
                    raise LiveHomeError(f"недоверенный адрес отметки: {part} — слишком много симлинков")
                target = os.readlink(part)
                if target.startswith("/"):
                    resolved = Path("/")
                pending = target.split("/") + pending
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise LiveHomeError(f"недоверенный адрес отметки: {part} не каталог")
            if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
                raise LiveHomeError(f"недоверенный адрес отметки: {part} открыт на запись чужим")
            resolved = part
        except FileNotFoundError:
            raise
        except OSError as error:
            raise LiveHomeError(
                f"недоверенный адрес отметки: {part} не читается ({error.strerror})") from error
    info = _lstat(resolved)
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise LiveHomeError(f"недоверенный адрес отметки: {resolved} не мой или открыт на запись чужим")
    return resolved


def _checked_checkout(target: Path) -> Path:
    """`hw-home set` отдаёт папке полное доверие: дальше её код запускает `hw-update`; ставь только свою копию."""
    try:
        if target.is_symlink():
            raise LiveHomeError(f"отказ: {target} — симлинк")
        resolved = Path(os.path.realpath(target))
        for part in (resolved, *resolved.parents):
            info = part.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022:
                raise LiveHomeError(f"недоверенный путь: {part}")
            if info.st_uid not in ((os.getuid(),) if part == resolved else (0, os.getuid())):
                raise LiveHomeError(f"недоверенный владелец: {part}")
        if not is_checkout(resolved):
            raise LiveHomeError(f"отказ: {target} не чекаут hollywool-agents (нет .git или orchestration/)")
        for rel in ("bin/hw-update", "orchestration/agents_home.py"):
            entry = resolved / rel
            if entry.is_symlink() or not entry.is_file():
                raise LiveHomeError(f"отказ: {rel} не обычный файл")
    except OSError as error:
        raise LiveHomeError(str(error)) from error
    return resolved


def _ensure_our_checkout(target: Path) -> Path:
    return _checked_checkout(target)


def set_live(home: Path, target: Path) -> Path | None:
    """Переставить отметку на чекаут атомарно (tmp-симлинк + os.replace).

    `hw-home set` отдаёт папке полное доверие: дальше её код запускает `hw-update`; поэтому ставь только свою копию.
    В отметку пишется realpath цели. Ссылки не перевязывает; возвращает прежнюю цель."""
    target = Path(os.path.abspath(os.path.expanduser(str(target))))
    if not target.exists() and not target.is_symlink():
        raise LiveHomeError(f"отказ: {target} не каталог")
    resolved = _ensure_our_checkout(target)
    marker = marker_path(home)
    try:
        directory = _trusted_marker_address(marker)
    except FileNotFoundError:
        _make_private_dir(marker.parent)
        directory = _trusted_marker_address(marker)
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise LiveHomeError(f"недоверенный адрес отметки: {directory} не открывается ({error.strerror})") from error
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise LiveHomeError(f"недоверенный адрес отметки: {directory} не мой или открыт на запись чужим")
        old = None
        try:
            info = os.stat(marker.name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISLNK(info.st_mode):
                raise LiveHomeError(f"отказ: {directory / marker.name} есть, но не симлинк; отметку не заменяю")
            old = Path(os.path.realpath(directory / os.readlink(marker.name, dir_fd=fd)))
        tmp = f".home-new-{secrets.token_hex(4)}"
        os.symlink(resolved, tmp, dir_fd=fd)
        try:
            os.replace(tmp, marker.name, src_dir_fd=fd, dst_dir_fd=fd)
        finally:
            try:
                os.unlink(tmp, dir_fd=fd)
            except FileNotFoundError:
                pass
        return old
    finally:
        os.close(fd)


def bootstrap_map(home: Path) -> list[tuple[str, Path]]:
    """Карта симлинков bootstrap: единственный источник — MAP из install/bootstrap.sh."""
    script = Path(__file__).resolve().parents[1] / "install" / "bootstrap.sh"
    try:
        text = script.read_text(encoding="utf-8")
    except OSError:
        return []
    block = text.split("MAP=(", 1)[1].split("\n)", 1)[0]
    entries: list[tuple[str, Path]] = []
    for raw in _MAP_ENTRY_RE.findall(block):
        src_rel, _, dst_raw = raw.partition(":")
        dst = dst_raw.replace("${HOME}", str(home)).replace("$HOME", str(home))
        entries.append((src_rel, Path(dst)))
    return entries


def _links_to_check(home: Path, live: Path) -> list[tuple[str, Path]]:
    """Все ссылки MAP плюс входы hw-ops/hw-permit (29.10 ставит их руками).
    Записи, чьего источника нет в живой папке, bootstrap сам пропускает —
    и проверка пропускает."""
    entries = bootstrap_map(home)
    known = {dst for _, dst in entries}
    extras = [("bin/hw-ops", home / ".local" / "bin" / "hw-ops"),
              ("bin/hw-permit", home / ".local" / "bin" / "hw-permit")]
    entries += [entry for entry in extras if entry[1] not in known]
    return [entry for entry in entries if entry[0] == "." or (live / entry[0]).exists()]


def _link_problem(dst: Path, expected: Path) -> str | None:
    if dst.is_symlink():
        try:
            target = dst.resolve(strict=True)
        except OSError:
            return f"{dst}: битая ссылка -> {os.readlink(dst)}"
        if target != expected.resolve():
            return f"{dst} -> {target} (ожидалось {expected.resolve()})"
        return None
    if dst.exists():
        return f"{dst}: не симлинк"
    return f"{dst}: ссылки нет"


def _commands(node: object) -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "command" and isinstance(value, str):
                found.append(value)
            else:
                found.extend(_commands(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_commands(item))
    return found


def _read_settings(home: Path) -> dict:
    """~/.claude/settings.json строго: без симлинков, только обычный файл,
    не больше 1 МБ, верхний уровень — объект, hooks — объект или отсутствует.
    Файла нет — пустой объект. Иначе LiveHomeError с причиной."""
    path = home / ".claude" / "settings.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise LiveHomeError(
            f"settings.json не читается: {error.strerror or error}") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise LiveHomeError("settings.json не читается: не обычный файл")
        chunks: list[bytes] = []
        total = 0
        while total <= SETTINGS_LIMIT:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > SETTINGS_LIMIT or info.st_size > SETTINGS_LIMIT:
            raise LiveHomeError(f"settings.json не читается: больше {SETTINGS_LIMIT} байт")
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise LiveHomeError(f"settings.json не читается: не JSON ({error})") from error
    if not isinstance(data, dict):
        raise LiveHomeError("settings.json не читается: верхний уровень не объект")
    if not isinstance(data.get("hooks", {}), dict):
        raise LiveHomeError("settings.json не читается: hooks не объект")
    return data


def _split_command(command: str) -> list[str] | None:
    """Токены команды; None — команда не разобрана (незакрытая кавычка и т.п.)."""
    try:
        return shlex.split(command)
    except ValueError:
        return None


def _path_token(token: str, home: Path) -> Path | None:
    """Токен-путь: начинается с / или ~/; внутри нет :// или @ — URL (в том
    числе с логином и паролем) не путь и не печатается."""
    if "://" in token or "@" in token:
        return None
    if token.startswith("~/"):
        return home / token[2:]
    if token.startswith("/"):
        return Path(token)
    return None


def _own_root(path: Path) -> Path | None:
    """Ближайший предок пути (включая его самого), где есть .git и
    orchestration/; None — такого нет, хук не наш."""
    current = path
    while True:
        if is_checkout(current):
            return current
        if current.parent == current:
            return None
        current = current.parent


def hook_roots(home: Path) -> tuple[list[Path], int]:
    """Корни наших чекаутов в командах хуков ~/.claude/settings.json: ближайший
    предок токена-пути, где есть .git и orchestration/. Сравниваются с живой
    папкой по realpath; команды и их токены не печатаются. Второе значение —
    сколько команд не разобралось."""
    data = _read_settings(home)
    roots: set[Path] = set()
    unparsed = 0
    for command in _commands(data.get("hooks", {})):
        tokens = _split_command(command)
        if tokens is None:
            unparsed += 1
            continue
        for token in tokens:
            path = _path_token(token, home)
            if path is None:
                continue
            try:
                resolved = path.resolve()
            except OSError:
                continue
            root = _own_root(resolved)
            if root is not None:
                roots.add(root)
    return sorted(roots), unparsed


def _check(home: Path) -> int:
    try:
        live = live_home(home)
        roots, unparsed = hook_roots(home)
    except LiveHomeError as error:
        print(f"hw-home: {error}", file=sys.stderr)
        return 1
    print(f"отметка: {marker_path(home)} -> {live}")
    problems: list[str] = []
    for src_rel, dst in _links_to_check(home, live):
        problem = _link_problem(dst, live / src_rel)
        if problem:
            problems.append(problem)
        else:
            print(f"  {dst} -> {dst.resolve()}")
    foreign_hooks = [root for root in roots if root != live]
    for root in foreign_hooks:
        problems.append(f"хуки ~/.claude/settings.json: корень {root} не живая папка ({live})")
    if unparsed:
        problems.append(f"хуки ~/.claude/settings.json: команд не разобрано: {unparsed} (кавычки?)")
    if not problems:
        print(f"одна папка: {live}")
        return 0
    print("расхождения:")
    for problem in problems:
        print(f"  {problem}")
    if len(problems) > len(foreign_hooks) or not foreign_hooks:
        print(f"предварительный просмотр (чужие ссылки вызовут REFUSE): {live}/bin/hw-update")
        repair = f"ADOPT_LINKS=1 {live}/bin/hw-update"
    else:
        repair = f"python3 {live}/install/register_hook.py"
    print(f"исправление одной командой: {repair}")
    return 1


def _set(home: Path, raw_path: str) -> int:
    try:
        old = set_live(home, Path(raw_path))
    except LiveHomeError as error:
        print(f"hw-home: {error}", file=sys.stderr)
        return 1
    live = live_home(home)
    print(f"отметка: {marker_path(home)} -> {live}")
    if old is not None:
        print(f"откат: hw-home set {shlex.quote(str(old))}")
    else:
        print(f"откат: rm {shlex.quote(str(marker_path(home)))} (отметки раньше не было)")
    print(f"ссылки не перевязаны: запусти {live}/bin/hw-update из новой папки")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hw-home",
        description="Живая папка hollywool-agents: hw-home — проверить, hw-home set <путь> — переставить отметку.")
    parser.add_argument("command", nargs="?", choices=("check", "set"), default="check",
                        help="check (по умолчанию) или set")
    parser.add_argument("path", nargs="?", help="чекаут hollywool-agents (для set)")
    args = parser.parse_args(argv)
    home_value = os.environ.get("HOME")
    if not home_value:
        print("hw-home: нет HOME, отметку не адресовать", file=sys.stderr)
        return 1
    home = Path(os.path.abspath(home_value))
    if args.command == "set":
        if not args.path:
            parser.error("set требует путь к чекауту hollywool-agents")
        return _set(home, args.path)
    return _check(home)


if __name__ == "__main__":
    sys.exit(main())
