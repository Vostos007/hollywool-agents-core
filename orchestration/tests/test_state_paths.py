"""orchestration/state_paths.py: нейтральный durable state (Jev, хуки, storefront model_choice)."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load_by_path():
    """Так модуль грузит scripts/model_choice.py в storefront: по пути файла, без пакета."""
    spec = importlib.util.spec_from_file_location("state_paths_by_path", ROOT / "orchestration" / "state_paths.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def paths(monkeypatch, tmp_path):
    for name in ("HW_STATE_HOME", "LANE_STATE_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HW_STATE_HOME", str(tmp_path / "state"))
    return load_by_path()


def test_contract_names_exist(paths):
    for name in ("state_root", "project_dir", "decisions_dir", "project_lock", "atomic_write_json"):
        assert callable(getattr(paths, name)), name


def test_state_root_order(monkeypatch, tmp_path):
    paths = load_by_path()
    monkeypatch.delenv("HW_STATE_HOME", raising=False)
    monkeypatch.setenv("LANE_STATE_HOME", str(tmp_path / "old"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert paths.state_root() == tmp_path / "old"
    monkeypatch.setenv("HW_STATE_HOME", str(tmp_path / "new"))
    assert paths.state_root() == tmp_path / "new"
    monkeypatch.delenv("HW_STATE_HOME")
    monkeypatch.delenv("LANE_STATE_HOME")
    assert paths.state_root() == tmp_path / "xdg" / paths.STATE_DIR_NAME


def test_worktree_and_checkout_share_one_project_dir(paths, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit",
                    "-q", "--allow-empty", "-m", "x"], check=True)
    tree = tmp_path / "tree"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "b", str(tree)], check=True)
    assert paths.project_dir(repo) == paths.project_dir(tree)
    assert paths.decisions_dir(repo) == paths.project_dir(repo) / "decisions"


def test_atomic_write_json_and_load_roundtrip(paths, tmp_path):
    target = tmp_path / "a" / "b.json"
    paths.atomic_write_json(target, {"k": "значение"})
    assert paths.load_json(target) == {"k": "значение"}
    assert not list(target.parent.glob(".state-*"))
    assert paths.load_json(tmp_path / "missing.json") is None


def test_broken_json_is_an_error_and_bytes_are_kept(paths, tmp_path):
    target = tmp_path / "bad.json"
    target.write_text("{не json", encoding="utf-8")
    with pytest.raises(paths.StateError):
        paths.load_json(target)
    assert target.read_text(encoding="utf-8") == "{не json"


def test_project_lock_is_exclusive_between_processes(paths, tmp_path):
    anchor = tmp_path / "p"
    anchor.mkdir()
    code = (
        "import sys,importlib.util;"
        f"s=importlib.util.spec_from_file_location('sp','{ROOT / 'orchestration' / 'state_paths.py'}');"
        "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
        "import fcntl;"
        f"h=open(m.project_dir('{anchor}')/m.LOCK_NAME,'a');"
        "fcntl.flock(h,fcntl.LOCK_EX|fcntl.LOCK_NB)"
    )
    env = {"HW_STATE_HOME": str(tmp_path / "state"), "PATH": "/usr/bin:/bin"}
    with paths.project_lock(anchor):
        held = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True)
        assert held.returncode != 0
    free = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True)
    assert free.returncode == 0, free.stderr


def test_migrate_decisions_copies_legacy_files_once(paths, tmp_path):
    project = tmp_path / "proj"
    legacy = project / "state" / "admissions"
    legacy.mkdir(parents=True)
    (legacy / "d1.json").write_text(json.dumps({"worker": "x"}), encoding="utf-8")
    (legacy / "bad.json").write_text("не json", encoding="utf-8")
    assert paths.migrate_decisions(project) == 1
    assert paths.migrate_decisions(project) == 0
    assert json.loads((paths.decisions_dir(project) / "d1.json").read_text(encoding="utf-8")) == {"worker": "x"}
