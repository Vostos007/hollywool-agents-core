"""Filesystem scan failures must not expose an unchecked review tree."""

import errno
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402


@pytest.mark.parametrize("error", [errno.ENAMETOOLONG, errno.EACCES, errno.EIO])
@pytest.mark.parametrize("source", ["lstat", "walk"])
@pytest.mark.parametrize("cover", [False, True])
def test_hidden_files_scan_errors(tmp_path, monkeypatch, source, error, cover):
    blocked = tmp_path / "unchecked"
    blocked.mkdir()
    visible_secret = tmp_path / ".env.example"
    visible_secret.touch()
    failure = OSError(error, "synthetic scan failure", str(blocked))

    if source == "lstat":
        original = Path.lstat

        def lstat(path, *args, **kwargs):
            if path == blocked:
                raise failure
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", lstat)
    else:
        original = hw_run.os.walk

        def walk(root, **kwargs):
            if kwargs.get("onerror"):
                kwargs["onerror"](failure)
            yield from original(root, **kwargs)

        monkeypatch.setattr(hw_run.os, "walk", walk)

    with pytest.raises(hw_run.HwRunError) as exc:
        hw_run._hidden_files(tmp_path, cover_closed=cover)
    assert f"не удалось проверить {blocked}: {error}" in str(exc.value)


@pytest.mark.parametrize("error, refused", [(errno.EIO, True), (errno.ESTALE, True), (errno.EACCES, False)])
def test_only_denied_access_covers_a_folder(tmp_path, monkeypatch, error, refused):
    """access() is False for every error; only a denial may hide the folder."""
    folder = tmp_path / "remote"
    folder.mkdir()
    scandir = hw_run.os.scandir

    def failing(path="."):
        if Path(path) == folder:
            raise OSError(error, "synthetic", str(folder))
        return scandir(path)

    monkeypatch.setattr(hw_run.os, "access", lambda path, mode: Path(path) != folder)
    monkeypatch.setattr(hw_run.os, "scandir", failing)
    if refused:
        with pytest.raises(hw_run.HwRunError, match="не удалось проверить"):
            hw_run._hidden_files(tmp_path, cover_closed=True)
    else:
        assert hw_run._hidden_files(tmp_path, cover_closed=True) == [folder]
