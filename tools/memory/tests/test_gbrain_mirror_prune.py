"""Прополка зеркала gbrain: внешнее поведение через запуск скрипта."""

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "gbrain_mirror_prune.py"


def run(root, *extra):
    return subprocess.run([sys.executable, str(SCRIPT), "--root", str(root), *extra],
                          capture_output=True, text=True, timeout=60)


def make(root: Path, count: int, current_index: int = -1) -> list[str]:
    names = [f"202611{day:02d}T030000Z" for day in range(1, count + 1)]
    for name in names:
        (root / name).mkdir(parents=True)
        (root / name / "page.md").write_text("x")
    os.symlink(root / names[current_index], root / "current")
    (root / "notes.txt").write_text("не трогать")
    return names


def test_keeps_last_seven_and_current(tmp_path):
    names = make(tmp_path, 10)
    proc = run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    left = sorted(p.name for p in tmp_path.iterdir() if p.is_dir() and not p.is_symlink())
    assert left == names[-7:]
    assert (tmp_path / "current").is_symlink() and (tmp_path / "notes.txt").exists()


def test_old_current_target_survives(tmp_path):
    names = make(tmp_path, 9, current_index=0)
    assert run(tmp_path).returncode == 0
    left = sorted(p.name for p in tmp_path.iterdir() if p.is_dir() and not p.is_symlink())
    assert left == [names[0]] + names[-7:]


def test_dry_run_changes_nothing(tmp_path):
    make(tmp_path, 9)
    proc = run(tmp_path, "--dry-run")
    assert proc.returncode == 0 and "удалить 2" in proc.stdout
    assert len([p for p in tmp_path.iterdir() if p.is_dir() and not p.is_symlink()]) == 9


def test_missing_current_refuses_without_deleting(tmp_path):
    make(tmp_path, 9)
    (tmp_path / "current").unlink()
    proc = run(tmp_path)
    assert proc.returncode == 1 and "ссылка" in proc.stderr
    assert len([p for p in tmp_path.iterdir() if p.is_dir()]) == 9


def test_current_outside_root_refuses(tmp_path):
    root = tmp_path / "mirror"
    make(root, 9)
    (root / "current").unlink()
    (tmp_path / "elsewhere").mkdir()
    os.symlink(tmp_path / "elsewhere", root / "current")
    assert run(root).returncode == 1
    assert len([p for p in root.iterdir() if p.is_dir() and not p.is_symlink()]) == 9


def test_missing_root_refuses(tmp_path):
    assert run(tmp_path / "nope").returncode == 1


def test_name_with_trailing_newline_is_not_a_set(tmp_path):
    names = make(tmp_path, 8)
    odd = tmp_path / "20261101T030000Z\n"
    odd.mkdir()
    assert run(tmp_path).returncode == 0
    assert odd.is_dir()  # не набор зеркала — не трогается
    assert not (tmp_path / names[0]).exists()


def test_current_switched_to_old_set_after_plan_stops(tmp_path, monkeypatch):
    sys.path.insert(0, str(SCRIPT.parent))
    try:
        import gbrain_mirror_prune as prune
    finally:
        sys.path.pop(0)
    names = make(tmp_path, 9)
    real_plan = prune.plan

    def plan_then_switch(root, keep):
        result = real_plan(root, keep)
        (root / "current").unlink()
        os.symlink(root / names[0], root / "current")  # переключили на набор из списка удаления
        return result

    monkeypatch.setattr(prune, "plan", plan_then_switch)
    assert prune.main(["--root", str(tmp_path)]) == 1
    assert (tmp_path / names[0]).is_dir()


# --- Долг #639: набор сменился после плана; ошибка удаления — не трассировка ----


def _module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("prune_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_set_replaced_by_symlink_after_plan_is_not_removed(tmp_path, monkeypatch, capsys):
    names = make(tmp_path / "m", 9)
    root = tmp_path / "m"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.md").write_text("чужое")
    mod = _module()
    real_plan = mod.plan

    def racing_plan(r, keep):
        kept, drop = real_plan(r, keep)
        victim = drop[0]
        import shutil
        shutil.rmtree(victim)
        os.symlink(elsewhere, victim)  # после плана набор подменён ссылкой
        return kept, drop

    monkeypatch.setattr(mod, "plan", racing_plan)
    assert mod.main(["--root", str(root)]) == 1
    assert (elsewhere / "keep.md").read_text() == "чужое"
    assert "изменился после плана" in capsys.readouterr().err
    assert names[0] in {p.name for p in root.iterdir()}


def test_rmtree_error_is_reported_not_traceback(tmp_path, monkeypatch, capsys):
    make(tmp_path / "m", 9)
    mod = _module()

    def boom(path):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(mod.shutil, "rmtree", boom)
    assert mod.main(["--root", str(tmp_path / "m")]) == 1
    err = capsys.readouterr().err
    assert "не удалён" in err and "No space left on device" in err
