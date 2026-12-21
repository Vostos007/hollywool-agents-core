import importlib.util
import os
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("installer", Path(__file__).resolve().parents[1] / "install_hw_run.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
SHA = "1" * 40

@pytest.fixture
def rig(tmp_path, monkeypatch):
    source = tmp_path / "source"
    home = tmp_path / "home"
    (home / ".local/bin").mkdir(parents=True)
    for name in installer.PAYLOAD:
        p = source / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("synthetic payload\n")
    (source / "bin/hw-run").chmod(0o755)
    monkeypatch.setattr(installer, "git", lambda source, *args: SHA if args[0] == "rev-parse" else "")
    return source, home, tmp_path / "receipt.json"

def test_dry_run_never_creates_link_or_receipt(rig):
    source, home, receipt = rig
    result = installer.install(source, home, SHA, receipt)
    assert result["applied"] is False
    assert not receipt.exists()
    assert not (home / ".local/bin/hw-run").exists()

def test_apply_changes_only_one_missing_entrypoint(rig):
    source, home, receipt = rig
    hook = home / ".agents/hooks/deny-dangerous.sh"
    hook.parent.mkdir(parents=True)
    hook.write_text("original guard")
    result = installer.install(source, home, SHA, receipt, apply=True)
    assert result["applied"] is True
    assert os.readlink(home / ".local/bin/hw-run") == str(source / "bin/hw-run")
    assert hook.read_text() == "original guard"
    assert receipt.is_file()

def test_existing_file_and_different_link_are_never_adopted(rig):
    source, home, receipt = rig
    target = home / ".local/bin/hw-run"
    target.write_text("owner bytes")
    with pytest.raises(ValueError, match="overwritten"):
        installer.install(source, home, SHA, receipt, apply=True)
    assert target.read_text() == "owner bytes"
    target.unlink()
    target.symlink_to("/synthetic/missing")
    with pytest.raises(ValueError, match="different existing link"):
        installer.install(source, home, SHA, receipt, apply=True)
    assert os.readlink(target) == "/synthetic/missing"

def test_dirty_or_wrong_sha_is_refused_before_effect(rig, monkeypatch):
    source, home, receipt = rig
    with pytest.raises(ValueError, match="commit"):
        installer.install(source, home, "2" * 40, receipt, apply=True)
    monkeypatch.setattr(installer, "git", lambda source, *args: SHA if args[0] == "rev-parse" else " M file")
    with pytest.raises(ValueError, match="not clean"):
        installer.install(source, home, SHA, receipt, apply=True)
    assert not receipt.exists()


def test_result_receipt_failure_rolls_back_link_and_preserves_preimage(rig, monkeypatch):
    source, home, receipt = rig
    original = installer.durable_new_json
    def fail_final(path, value):
        if str(path).endswith(".result"):
            raise OSError("synthetic full disk")
        original(path, value)
    monkeypatch.setattr(installer, "durable_new_json", fail_final)
    with pytest.raises(OSError, match="synthetic"):
        installer.install(source, home, SHA, receipt, apply=True)
    import json
    assert json.loads(receipt.read_text())["preimage"] == "absent"
    assert not (home / ".local/bin/hw-run").is_symlink()


def test_existing_receipt_and_receipt_symlink_are_not_overwritten(rig):
    source, home, receipt = rig
    receipt.write_text("original evidence")
    with pytest.raises(FileExistsError):
        installer.install(source, home, SHA, receipt, apply=True)
    assert receipt.read_text() == "original evidence"
    receipt.unlink()
    preserved = receipt.with_name("preserved.json")
    preserved.write_text("unrelated evidence")
    receipt.symlink_to(preserved)
    with pytest.raises(FileExistsError):
        installer.install(source, home, SHA, receipt, apply=True)
    assert preserved.read_text() == "unrelated evidence"
    assert not (home / ".local/bin/hw-run").is_symlink()


def test_partial_json_write_is_never_published(rig, monkeypatch):
    source, home, receipt = rig
    def partial_then_fail(value, stream, **kwargs):
        stream.write('{"partial":')
        raise OSError("synthetic interrupted write")
    monkeypatch.setattr(installer.json, "dump", partial_then_fail)
    with pytest.raises(OSError, match="interrupted"):
        installer.install(source, home, SHA, receipt, apply=True)
    assert not receipt.exists()
    assert not list(receipt.parent.glob(".hw-run-receipt-*"))
    assert not (home / ".local/bin/hw-run").is_symlink()


@pytest.mark.parametrize("stage", ["json", "file_fsync", "publish", "directory_fsync"])
def test_final_receipt_faults_leave_preimage_not_false_success(rig, monkeypatch, stage):
    import json
    import stat
    source, home, receipt = rig
    result = receipt.with_name(receipt.name + ".result")
    original_dump, original_fsync = installer.json.dump, installer.os.fsync
    original_link, original_dir = installer.os.link, installer.fsync_directory
    def dump(value, stream, **kwargs):
        if stage == "json" and value.get("applied"):
            stream.write('{"partial":')
            raise OSError("fault json")
        return original_dump(value, stream, **kwargs)
    def fsync(fd):
        if stage == "file_fsync" and receipt.exists() and stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("fault file_fsync")
        return original_fsync(fd)
    def link(src, dst):
        if stage == "publish" and Path(dst) == result:
            raise OSError("fault publish")
        return original_link(src, dst)
    def directory(path):
        if stage == "directory_fsync" and result.exists():
            raise OSError("fault directory_fsync")
        return original_dir(path)
    monkeypatch.setattr(installer.json, "dump", dump)
    monkeypatch.setattr(installer.os, "fsync", fsync)
    monkeypatch.setattr(installer.os, "link", link)
    monkeypatch.setattr(installer, "fsync_directory", directory)
    with pytest.raises(OSError, match="fault"):
        installer.install(source, home, SHA, receipt, apply=True)
    assert json.loads(receipt.read_text())["applied"] is False
    assert not result.exists()
    assert not (home / ".local/bin/hw-run").is_symlink()
    assert not list(receipt.parent.glob(".hw-run-receipt-*"))
