import json
import shutil
import subprocess
import sys
from pathlib import Path

LIVE_INSTALL = Path(__file__).resolve().parent.parent  # install/ живого чекаута канона


def _mini_checkout(tmp_path: Path) -> Path:
    root = tmp_path / "canon"
    (root / "install").mkdir(parents=True)
    (root / "hooks").mkdir(parents=True)
    (root / "hooks" / "instructions_check.py").write_text("print('ok')\n")
    # hook-reg: сторож запуска агентов обязателен для регистрации — merge
    # отказывает (rc 1), если его нет в чекауте, а не регистрирует половину.
    (root / "hooks" / "no_hidden_agents.py").write_text("print('ok')\n")
    for name in ("no_named_subagents.py",):
        (root / "hooks" / name).write_text("print('ok')\n")
    shutil.copy2(LIVE_INSTALL / "register_hook.py", root / "install" / "register_hook.py")
    return root


def _run_register(root: Path, home: Path):
    return subprocess.run([sys.executable, str(root / "install" / "register_hook.py"), "--home", str(home)],
                          capture_output=True, text=True)


def test_register_hook_updates_stale_mac_path_to_checkout(tmp_path: Path):
    root = _mini_checkout(tmp_path)
    home = tmp_path / "home"
    r1 = _run_register(root, home)
    assert r1.returncode == 0

    sp = home / ".claude" / "settings.json"
    data = json.loads(sp.read_text())
    stale_root = "/" + "Users" + "/vostos/Dev/hollywool-agents"
    data["hooks"]["InstructionsLoaded"][0]["hooks"][0]["command"] = \
        f'python3 "{stale_root}/hooks/instructions_check.py"'
    sp.write_text(json.dumps(data))

    r2 = _run_register(root, home)
    assert r2.returncode == 0
    res = json.loads(r2.stdout)
    assert res["already"] is False
    assert res["updated"] is True

    data = json.loads(sp.read_text())
    cmd = data["hooks"]["InstructionsLoaded"][0]["hooks"][0]["command"]
    assert str(root / "hooks" / "instructions_check.py") in cmd
    assert ("/" + "Users/vostos/Dev") not in cmd


def test_register_hook_refuses_when_hook_file_missing(tmp_path: Path):
    root = _mini_checkout(tmp_path)
    (root / "hooks" / "instructions_check.py").unlink()
    home = tmp_path / "home"

    r = _run_register(root, home)
    assert r.returncode == 1
    assert "не найден" in r.stdout
    assert not (home / ".claude" / "settings.json").exists()


def test_register_hook_refuses_when_guard_file_missing(tmp_path: Path):
    """hook-reg: чекаут без сторожа lane-пути — регистрация отказывает,
    а не ставит InstructionsLoaded и молчит про отсутствие гейта."""
    root = _mini_checkout(tmp_path)
    (root / "hooks" / "no_hidden_agents.py").unlink()
    home = tmp_path / "home"

    r = _run_register(root, home)
    assert r.returncode == 1
    assert "не найден" in r.stdout
    assert "no_hidden_agents.py" in r.stdout
    assert not (home / ".claude" / "settings.json").exists()
