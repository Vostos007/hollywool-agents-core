#!/usr/bin/env python3
"""Пути durable state агентов: один каталог на проект вне репозиториев.

Корень: `$HW_STATE_HOME` (или прежнее `$LANE_STATE_HOME`), затем
`${XDG_STATE_HOME:-~/.local/state}/hollywool-agents/`. Внутри — по каталогу на
проект: `<root>/<project_id>/decisions/*.json` (решения допуска Jev),
`<root>/<project_id>/…` (прочее состояние Jev и хуков).

`project_id` — sha256(git-common-dir якоря)[:16]; git нет — sha256 абсолюта
каталога. Репозиторий и все его деревья разрешаются в один каталог состояния.

Только stdlib: модуль грузится по пути файла из чужих репозиториев
(Shopware: scripts/model_choice.py).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

STATE_DIR_NAME = "hollywool-agents"
LOCK_NAME = "project.lock"
LEGACY_ADMISSIONS_RELATIVE = Path("state/admissions")

_ID_CACHE: dict[str, str] = {}


class StateError(RuntimeError):
    """Durable state не читается: отказ с именем файла, байты сохранены."""


def state_root() -> Path:
    """Корень durable state: $HW_STATE_HOME → $LANE_STATE_HOME → XDG_STATE_HOME → умолчание."""
    for name in ("HW_STATE_HOME", "LANE_STATE_HOME"):
        override = os.environ.get(name)
        if override:
            return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg).expanduser() / STATE_DIR_NAME
    return Path.home() / ".local" / "state" / STATE_DIR_NAME


def _git_common_dir(anchor: Path) -> str:
    """Общий .git якоря (стабилен для всех деревьев репозитория); пусто — нет git.

    Читается с диска, без подпроцесса: `anchor/.git`-каталог — главный чекаут;
    `.git`-файл `gitdir: <…>/worktrees/<имя>` — дерево, общий dir лежит в
    `<…>/worktrees/<имя>/commondir`; иное — git нет.
    """
    dot = anchor / ".git"
    try:
        if dot.is_dir():
            return str(dot.resolve())
        if dot.is_file():
            text = dot.read_text(encoding="utf-8", errors="replace").strip()
            prefix = "gitdir:"
            if not text.startswith(prefix):
                return ""
            git_dir = Path(text[len(prefix):].strip())
            if not git_dir.is_absolute():
                git_dir = anchor / git_dir
            common_file = git_dir / "commondir"
            if common_file.is_file():
                common = Path(common_file.read_text(encoding="utf-8", errors="replace").strip())
                if not common.is_absolute():
                    common = git_dir / common
                return str(common.resolve())
            return str(git_dir.resolve())
    except OSError:
        return ""
    return ""


def project_id(anchor) -> str:
    """Стабильный идентификатор проекта якоря: sha256 git-common-dir/пути."""
    anchor = Path(anchor).resolve()
    key = str(anchor)
    if key in _ID_CACHE:
        return _ID_CACHE[key]
    common = _git_common_dir(anchor)
    identity = common if common else key
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    _ID_CACHE[key] = digest
    return digest


def project_dir(anchor) -> Path:
    """Каталог durable state проекта: <root>/<project_id>."""
    directory = state_root() / project_id(anchor)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def decisions_dir(project) -> Path:
    """Каталог решений допуска Jev проекта."""
    return project_dir(project) / "decisions"


def atomic_write_bytes(path: Path, data: bytes, prefix: str = ".state-") -> None:
    """Атомарная запись байтов с фиксацией файла и каталога."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: dict) -> None:
    """Атомарная запись JSON: tmp в каталоге назначения + os.replace."""
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
    atomic_write_bytes(path, payload)


def load_json(path: Path) -> dict | None:
    """JSON durable state; файла нет — None, битый — StateError (байты целы)."""
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateError(f"{path} не читается: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StateError(f"{path} повреждён ({exc}); прежние байты сохранены") from exc
    if not isinstance(data, dict):
        raise StateError(f"{path} повреждён: не объект; прежние байты сохранены")
    return data


@contextmanager
def project_lock(anchor):
    """Эксклюзивный замок проекта; держится короткими секциями."""
    lock_path = project_dir(anchor) / LOCK_NAME
    with open(lock_path, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield lock_path
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def migrate_decisions(project) -> int:
    """Копия решений допуска из state/admissions проекта; возврат — число файлов."""
    project = Path(project)
    durable = decisions_dir(project)
    legacy = project / LEGACY_ADMISSIONS_RELATIVE
    if not legacy.is_dir():
        return 0
    moved = 0
    for source in sorted(legacy.glob("*.json")):
        target = durable / source.name
        if target.exists():
            continue
        try:
            data = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        atomic_write_json(target, data)
        moved += 1
    return moved
