"""Publish a worker-readable runtime tree for isolated work turns.

The listener (or install.sh after a release) copies only what the worker's
PreToolUse hook needs (stdlib + copied modules). Layout mirrors the main
release: versioned directory + atomic ``current`` symlink swap.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from pathlib import Path

# Hook imports routing → roles; routes.toml must sit next to routing.py and
# fallback_ids.toml next to roles.py (roles refuses to import without it).
_RUNTIME_FILES = (
    "tools/hh/deny_hook.py",
    "tools/hh/routing.py",
    "tools/hh/roles.py",
    "tools/hh/fallback_ids.toml",
    "tools/hh/routes.toml",
)


def runtime_version_id(source_root: Path) -> str:
    digest = hashlib.sha256()
    root = source_root.resolve()
    for rel in _RUNTIME_FILES:
        path = root / rel
        digest.update(rel.encode())
        if path.is_file():
            digest.update(path.read_bytes())
        else:
            digest.update(b"<missing>")
    return digest.hexdigest()[:12]


def resolve_current(runtime_root: Path) -> Path:
    link = Path(runtime_root) / "current"
    target = link.resolve()
    if not target.is_dir():
        raise FileNotFoundError(f"work runtime current missing: {link}")
    return target


def _release_complete(release: Path) -> bool:
    return all((release / rel).is_file() for rel in _RUNTIME_FILES)


def _ensure_publish_roots(runtime_root: Path, releases_dir: Path) -> None:
    runtime_root.mkdir(parents=True, exist_ok=True)
    os.chmod(runtime_root, 0o755)
    releases_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(releases_dir, 0o755)


def _activate_release(runtime_root: Path, release: Path, releases_dir: Path) -> Path:
    current = runtime_root / "current"
    tmp = runtime_root / f".current.new-{uuid.uuid4().hex}"
    tmp.symlink_to(release, target_is_directory=True)
    tmp.replace(current)
    _ensure_read_only_tree(release)
    _prune_releases(releases_dir, keep_besides_current=3)
    return release.resolve()


def _prune_releases(releases_dir: Path, *, keep_besides_current: int) -> None:
    try:
        current = (releases_dir.parent / "current").resolve()
    except (OSError, RuntimeError):
        return
    try:
        entries = [path for path in releases_dir.iterdir() if path.is_dir()]
    except FileNotFoundError:
        return
    keep = {current}
    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except FileNotFoundError:
            return 0.0

    ranked = sorted(
        (path for path in entries if path.resolve() not in keep),
        key=_mtime,
        reverse=True,
    )
    for path in ranked[keep_besides_current:]:
        try:
            if path.resolve() in keep:
                continue
        except FileNotFoundError:
            continue
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            continue


def publish(runtime_root: Path, source_root: Path) -> Path:
    """Idempotent atomic publish; returns the resolved ``current`` tree path."""
    runtime_root = Path(runtime_root)
    source_root = Path(source_root).resolve()
    version = runtime_version_id(source_root)
    releases_dir = runtime_root / "releases"
    current = runtime_root / "current"
    _ensure_publish_roots(runtime_root, releases_dir)

    if current.is_symlink():
        try:
            active = current.resolve()
        except (OSError, RuntimeError):
            active = None
        if active and active.is_dir() and runtime_version_id(active) == version and _release_complete(active):
            _ensure_read_only_tree(active)
            return active

    for candidate in sorted(releases_dir.glob(f"{version}*"), key=lambda p: p.stat().st_mtime, reverse=True):
        # The name is only a hint: a changed tree must never be activated again.
        if (candidate.is_dir() and _release_complete(candidate)
                and runtime_version_id(candidate) == version):
            return _activate_release(runtime_root, candidate, releases_dir)

    release = releases_dir / f"{version}-{uuid.uuid4().hex[:8]}"
    staging = runtime_root / f".staging-{uuid.uuid4().hex}"
    try:
        for rel in _RUNTIME_FILES:
            src = source_root / rel
            dst = staging / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        _ensure_read_only_tree(staging)
        staging.rename(release)
        return _activate_release(runtime_root, release, releases_dir)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _ensure_read_only_tree(root: Path) -> None:
    """World-readable, not group/world writable (worker may read, not patch)."""
    for dirpath, dirnames, filenames in os.walk(root):
        path = Path(dirpath)
        path.chmod(0o755)
        for name in dirnames:
            (path / name).chmod(0o755)
        for name in filenames:
            (path / name).chmod(0o644)