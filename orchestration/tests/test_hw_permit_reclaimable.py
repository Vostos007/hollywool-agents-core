"""CI test admission uses conservative reclaimable memory estimates."""
import pytest

from test_hw_permit_memory_capacity import M, group, hw, service  # noqa: F401


def stat(inactive=207, slab=262, dirty=0, writeback=0):
    return (f"inactive_file {inactive*M}\nslab_reclaimable {slab*M}\n"
            f"file_dirty {dirty*M}\nfile_writeback {writeback*M}\n")


@pytest.mark.parametrize("priority,kind,stats,head,ok", [
    ("ci", "tests", stat(), 843, True),
    ("ci", "tests", stat(inactive=300, dirty=300), 636, False),
    ("ci", "tests", stat(inactive=300, dirty=100, writeback=50), 786, True),
    ("ci", "tests", stat(inactive=800, slab=800), 1436, True),
    ("ci", "tests", stat().replace("file_dirty 0\n", ""), 636, False),
    ("ci", "tests", stat().replace("file_writeback 0\n", ""), 636, False),
    ("ci", "tests", stat().replace("file_dirty 0", "file_dirty broken"), 636, False),
    ("ci", "tests", stat().replace("slab_reclaimable 274726912\n", ""), 843, True),
    ("ci", "tests", stat().replace("slab_reclaimable 274726912", "slab_reclaimable -1"), 843, True),
    ("ci", "tests", stat(dirty=901), 636, False),
    ("ci", "tests", stat(writeback=901), 636, False),
    ("ci", "tests", stat(inactive=901), 636, False),
    ("ci", "tests", stat(dirty=500, writeback=401), 636, False),
    ("ci", "lane", stat(), 636, False),
    ("ci", "review", stat(), 636, False),
    ("local", "tests", stat(), 636, False),
    ("ci", None, stat(), 636, False),
    ("ci", "tests", stat(inactive=0, slab=0), 636, False),
    ("ci", "tests", None, 636, False),
])
def test_reclaimable_memory(hw, monkeypatch, priority, kind, stats, head, ok):
    monkeypatch.setenv("HW_PERMIT_PRIORITY", priority)
    path = group(service(hw), 1536*M, 2048*M, 900*M)
    if stats is not None:
        (path / "memory.stat").write_text(stats)
    result = hw.resources() if kind is None else hw.resources(kind)
    assert result["parent_head_mb"] == head
    assert result["mem_ok"] is ok
    assert result["memory_unknown"] is None


def test_slab_alone_does_not_admit(hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "ci")
    path = group(service(hw), 1536*M, 2048*M, 1100*M)
    (path / "memory.stat").write_text(stat())
    result = hw.resources("tests")
    assert result["parent_head_mb"] == 643
    assert result["mem_ok"] is False


def test_unreadable_stat_keeps_current(hw, monkeypatch):
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "ci")
    path = group(service(hw), 1536*M, 2048*M, 900*M)
    original = hw._read_small

    def read(pathname):
        if pathname == path / "memory.stat":
            raise PermissionError("unreadable")
        return original(pathname)

    monkeypatch.setattr(hw, "_read_small", read)
    result = hw.resources("tests")
    assert result["parent_head_mb"] == 636
    assert result["mem_ok"] is False
    assert result["memory_unknown"] is None
