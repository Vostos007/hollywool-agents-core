"""Isolated publish tests for tools/hh/work_runtime.py (issue 923).

Every input is synthetic: bytes and paths are generated under pytest's
tmp_path from the module's declared _RUNTIME_FILES tuple alone. No repo
files, customer or system data, hostnames, ids or live paths are read.
"""
import os
import stat
from pathlib import Path

import pytest

from tools.hh import work_runtime


def _write_source(source: Path, marker: str = "v1") -> None:
    """Materialise a fully synthetic source tree for the declared tuple."""
    for rel in work_runtime._RUNTIME_FILES:
        dest = source / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(f"synthetic {marker} {rel}\n".encode("ascii"))


def _release_names(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "releases").iterdir())


def _no_hidden_leftovers(root: Path) -> None:
    """Neither .staging-* nor .current.new-* scratch entries may survive."""
    assert not [p for p in root.iterdir() if p.name.startswith(".")]


def test_publish_activates_complete_release_from_synthetic_source(tmp_path):
    source = tmp_path / "source"
    _write_source(source)
    root = tmp_path / "runtime"

    current = work_runtime.publish(root, source)

    assert current.is_dir()
    assert (root / "current").is_symlink()
    assert (root / "current").resolve() == current
    assert work_runtime.resolve_current(root) == current
    # release directory is named after the content version of the tuple
    version = work_runtime.runtime_version_id(source)
    assert current.name.startswith(version)
    for rel in work_runtime._RUNTIME_FILES:
        assert (current / rel).is_file()
        assert (current / rel).read_bytes() == (source / rel).read_bytes()
    _no_hidden_leftovers(root)


def test_publish_twice_with_same_source_is_noop_reuse(tmp_path):
    source = tmp_path / "source"
    _write_source(source)
    root = tmp_path / "runtime"
    first = work_runtime.publish(root, source)
    before = _release_names(root)

    second = work_runtime.publish(root, source)

    assert second == first
    assert (root / "current").resolve() == first
    assert _release_names(root) == before
    _no_hidden_leftovers(root)


def test_changed_source_publishes_new_release_and_keeps_old(tmp_path):
    source = tmp_path / "source"
    _write_source(source)
    root = tmp_path / "runtime"
    first = work_runtime.publish(root, source)
    old_version = work_runtime.runtime_version_id(source)

    changed_rel = work_runtime._RUNTIME_FILES[0]
    (source / changed_rel).write_bytes(b"synthetic v2 changed\n")
    second = work_runtime.publish(root, source)

    assert work_runtime.runtime_version_id(source) != old_version
    assert second != first
    assert (root / "current").resolve() == second
    assert (second / changed_rel).read_bytes() == b"synthetic v2 changed\n"
    for rel in work_runtime._RUNTIME_FILES:
        assert (second / rel).read_bytes() == (source / rel).read_bytes()
    # previous release stays on disk with its original bytes
    assert first.is_dir()
    assert (first / changed_rel).read_bytes() != b"synthetic v2 changed\n"
    assert len(_release_names(root)) == 2
    _no_hidden_leftovers(root)


def test_reverted_source_rolls_back_to_previous_release_content(tmp_path):
    source = tmp_path / "source"
    _write_source(source)
    root = tmp_path / "runtime"
    first = work_runtime.publish(root, source)
    changed_rel = work_runtime._RUNTIME_FILES[1]
    original_bytes = (source / changed_rel).read_bytes()

    (source / changed_rel).write_bytes(b"synthetic v2 changed\n")
    interim = work_runtime.publish(root, source)
    assert interim != first

    # revert the source: the existing previous release must be re-activated
    (source / changed_rel).write_bytes(original_bytes)
    rolled = work_runtime.publish(root, source)

    assert rolled == first
    assert (root / "current").resolve() == first
    assert (first / changed_rel).read_bytes() == original_bytes
    # rollback reuses the stored release, it must not mint a third one
    assert len(_release_names(root)) == 2
    _no_hidden_leftovers(root)


def test_missing_input_preserves_current_link_and_cleans_staging(tmp_path):
    source = tmp_path / "source"
    _write_source(source)
    root = tmp_path / "runtime"
    first = work_runtime.publish(root, source)
    releases_before = _release_names(root)
    published_bytes = {rel: (first / rel).read_bytes() for rel in work_runtime._RUNTIME_FILES}

    # routes.toml is copied last, so staging holds partial content on failure
    missing_rel = work_runtime._RUNTIME_FILES[-1]
    (source / missing_rel).unlink()

    with pytest.raises(FileNotFoundError):
        work_runtime.publish(root, source)

    # current link untouched and still serving the complete previous release
    assert (root / "current").is_symlink()
    assert (root / "current").resolve() == first
    for rel, expected in published_bytes.items():
        assert (first / rel).is_file()
        assert (first / rel).read_bytes() == expected
    # partial staging removed, no half-published release left behind
    _no_hidden_leftovers(root)
    assert _release_names(root) == releases_before


def test_safe_modes_under_hostile_umask(tmp_path):
    source = tmp_path / "source"
    _write_source(source)
    root = tmp_path / "runtime"
    old_mask = os.umask(0o077)
    try:
        current = work_runtime.publish(root, source)
        # the no-op reuse path must re-assert safe modes as well
        reuse = work_runtime.publish(root, source)
    finally:
        os.umask(old_mask)

    assert reuse == current
    assert stat.S_IMODE(root.stat().st_mode) == 0o755
    assert stat.S_IMODE((root / "releases").stat().st_mode) == 0o755
    # world-readable, not group/world writable: dirs 0755, files 0644
    for dirpath, _dirnames, filenames in os.walk(current):
        assert stat.S_IMODE(os.stat(dirpath).st_mode) == 0o755
        for name in filenames:
            assert stat.S_IMODE(os.stat(os.path.join(dirpath, name)).st_mode) == 0o644
