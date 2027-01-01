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


def active(mib, file=707, anon=193):
    return f"active_file {mib*M}\nfile {file*M}\nanon {anon*M}\n"


@pytest.mark.parametrize("extra,dirty,head,ok", [
    (active(500), 0, 1343, True),     # #757: чистый активный кэш вытесняется так же
    (active(500), 300, 1043, True),
    (active(500), 707, 636, False),   # всё грязное: освобождать нечего
    (active(694), 0, 843, True),      # больше, чем file: активному нет веры
    (active(500, anon=194), 0, 843, True),  # anon + file больше занятого
    (active(0, file=0, anon=900), 0, 636, False),    # неактивный кэш больше всего файлового
    (active(500, file=206), 0, 636, False),
    (active(0, file=207, anon=694), 0, 636, False),  # вместе с anon больше занятого
    ("file broken\n", 0, 636, False),
    (f"active_file {500*M}\n", 0, 843, True),  # сверить не с чем
    ("active_file broken\n", 0, 636, False),
    (active(500) + f"active_file {1*M}\n", 0, 636, False),  # повтор ключа: статистике нет веры
    (f"inactive_file {300*M}\n", 0, 636, False),
])
def test_clean_active_page_cache_is_reclaimable(hw, monkeypatch, extra, dirty, head, ok):
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "ci")
    path = group(service(hw), 1536*M, 2048*M, 900*M)
    (path / "memory.stat").write_text(stat(dirty=dirty) + extra)
    result = hw.resources("tests")
    assert (result["parent_head_mb"], result["mem_ok"]) == (head, ok)
    assert hw.resources("lane")["parent_head_mb"] == 636  # только для тестов CI


def test_night_flag_counts_clean_cache_for_local_tests_only(hw, monkeypatch):
    """Ночной запуск тестов: кэш вытесняется и у местных тестов; грязный и память программ — заняты."""
    monkeypatch.setenv("HW_PERMIT_PRIORITY", "local")
    path = group(service(hw), 1536*M, 2048*M, 900*M)
    (path / "memory.stat").write_text(stat() + active(500))
    assert hw.resources("tests")["parent_head_mb"] == 636  # без флага, как прежде
    monkeypatch.setattr(hw, "NIGHT_CACHE_FREE", True)
    assert hw.resources("tests")["parent_head_mb"] == 1343
    assert hw.resources("lane")["parent_head_mb"] == 636
    (path / "memory.stat").write_text(stat(inactive=0) + active(0, file=0, anon=900))
    assert hw.resources("tests")["mem_ok"] is False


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
