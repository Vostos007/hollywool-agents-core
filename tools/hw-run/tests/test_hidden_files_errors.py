"""Filesystem scan failures must not expose an unchecked review tree."""

import errno
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402


@pytest.mark.parametrize("error", [errno.ENAMETOOLONG, errno.EACCES, errno.EIO])
@pytest.mark.parametrize("source", ["lstat", "walk"])
def test_hidden_files_scan_errors(tmp_path, monkeypatch, source, error):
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
        hw_run._hidden_files(tmp_path)
    assert f"не удалось проверить {blocked}: {error}" in str(exc.value)
