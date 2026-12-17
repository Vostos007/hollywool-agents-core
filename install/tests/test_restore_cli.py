import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from instructions import InstructionsError, MARKER_KEY, MATRIX, restore, sync

from test_matrix import make_roots

INSTALL = Path(__file__).resolve().parent.parent


def test_instructions_restore_from_backup(tmp_path):
    """Sol-P0: возврат только по активной state-записи, совпадению SHA и записанному бэкапу."""
    root, home = make_roots(tmp_path)
    target = home / ".zcode" / "AGENTS.md"
    target.write_text("# ручное zcode-ядро\n")
    assert sync(["zcode"], adopt=True, root=root, home=home)["refused"] == []
    out = restore("zcode", root=root, home=home)
    backups = list((home / ".zcode").glob("AGENTS.md.contour-bak-*"))
    assert len(backups) == 1 and out["restored_from"] == str(backups[0])
    assert target.read_text() == "# ручное zcode-ядро\n"
    state = json.loads((root / ".contour-state.json").read_text())
    assert str(target) not in state["last_generated"]


def test_instructions_restore_created_file_removed(tmp_path):
    root, home = make_roots(tmp_path)
    assert sync(["zcode"], root=root, home=home)["refused"] == []
    out = restore("zcode", root=root, home=home)
    assert out.get("removed") is True and not (home / ".zcode" / "AGENTS.md").exists()


def test_instructions_restore_rerejected_after_manual_edit(tmp_path):
    """Sol-P0 (перепроверка): повторный restore после ручной правки не заменяет файл старым бэкапом."""
    root, home = make_roots(tmp_path)
    target = home / ".zcode" / "AGENTS.md"
    target.write_text("# ручное ядро\n")
    assert sync(["zcode"], adopt=True, root=root, home=home)["refused"] == []
    target.write_text("# ручная правка после sync\n")
    with pytest.raises(InstructionsError) as ei:
        restore("zcode", root=root, home=home)
    assert "отличается" in str(ei.value)
    assert target.read_text() == "# ручная правка после sync\n"
    backups = list((home / ".zcode").glob("AGENTS.md.contour-bak-*"))
    assert backups and backups[0].read_text() == "# ручное ядро\n"


def test_instructions_restore_refuses_without_state(tmp_path):
    """Sol-P0: state нет - restore невозможен даже при наличии постороннего бэкап-файла рядом."""
    root, home = make_roots(tmp_path)
    target = home / ".zcode" / "AGENTS.md"
    target.write_text("# ручное ядро\n")
    (home / ".zcode" / "AGENTS.md.contour-bak-20260904T000000Z").write_text("# посторонний бэкап\n")
    with pytest.raises(InstructionsError) as ei:
        restore("zcode", root=root, home=home)
    assert "нет активной state-записи" in str(ei.value)
    assert target.read_text() == "# ручное ядро\n"


def test_instructions_restore_refuses_without_target(tmp_path):
    root, home = make_roots(tmp_path)
    with pytest.raises(Exception):
        restore("zcode", root=root, home=home)


def test_instructions_restore_opencode_managed_key_only(tmp_path):
    """Sol-P0: shared-JSON восстанавливается только в управляемой части - посторонние ключи целы."""
    root, home = make_roots(tmp_path)
    cfg = home / ".config" / "opencode" / "opencode.json"
    cfg.write_text('{"model": "m"}\n')
    oc = replace(next(r for r in MATRIX if r.harness == "opencode"), verified=True)
    from instructions import sync_rows
    assert sync_rows([oc], adopt=True, root=root, home=home)[0]["refused"] == []
    data = json.loads(cfg.read_text())
    data["custom_owner_key"] = "не трогать"
    cfg.write_text(json.dumps(data))
    out = restore("opencode", root=root, home=home)
    after = json.loads(cfg.read_text())
    assert "instructions" not in after and after["custom_owner_key"] == "не трогать"
    assert after["model"] == "m"
    assert any(a.get("removed_key") == "instructions" for a in out["actions"])


def test_instructions_restore_opencode_full_rollback_with_foreign_key(tmp_path):
    """Sol-P1 (перепроверка 3): исходный opencode.json с ЧУЖИМИ instructions - rollback
    возвращает ключ, де-нейтрализует AGENTS.md и удаляет ОБЕ state-записи (без раннего выхода)."""
    from dataclasses import replace as _r
    from instructions import sync_rows, _state_load, STATE_FILE as _SF
    root, home = make_roots(tmp_path)
    cfg = home / ".config" / "opencode" / "opencode.json"
    cfg.write_text(json.dumps({"model": "m", "instructions": ["/чужой/старый/путь.md"]}))
    agents = home / ".config" / "opencode" / "AGENTS.md"
    agents_src = "# чужие глобальные правила\n"
    agents.write_text(agents_src)
    oc = _r(next(r for r in MATRIX if r.harness == "opencode"), verified=True)
    assert sync_rows([oc], adopt=True, root=root, home=home)[0]["refused"] == []
    out = restore("opencode", root=root, home=home)
    assert json.loads(cfg.read_text())["instructions"] == ["/чужой/старый/путь.md"]
    assert agents.read_text() == agents_src
    state = json.loads((root / _SF).read_text())
    assert str(cfg) not in state["last_generated"] and str(agents) not in state["last_generated"]
    assert any(a.get("restored_key") for a in out["actions"])


def test_cli_sync_check_executables_smoke(tmp_path):
    """Smoke на машине с единственным харнессом Фазы A (zcode) - check реально зелёный."""
    root = tmp_path / "agents"
    home = tmp_path / "home"
    (root / "adapters").mkdir(parents=True)
    (root / "CANON.md").write_text("# CANON (1c-canonical-kernel-sentinel)\n")
    (home / ".zcode").mkdir(parents=True)
    env = {"PATH": "/usr/bin:/bin", "AGENTS_HOME": str(root)}
    r = subprocess.run([sys.executable, str(INSTALL / "sync"), "--root", str(root), "--home", str(home),
                        "--harness", "zcode"], capture_output=True, text=True, env=env)
    assert r.returncode == 0 and MARKER_KEY in (home / ".zcode" / "AGENTS.md").read_text()
    r2 = subprocess.run([sys.executable, str(INSTALL / "check"), "--root", str(root), "--home", str(home)],
                        capture_output=True, text=True, env=env)
    assert r2.returncode == 0 and json.loads(r2.stdout)["ok"] is True


def test_cli_check_allow_unverified_first_install(tmp_path):
    """Sol-P1: первичная установка не красна из-за непробенных строк; строгий режим - красный."""
    root = tmp_path / "agents"
    home = tmp_path / "home"
    (root / "adapters").mkdir(parents=True)
    (root / "CANON.md").write_text("# CANON (1c-canonical-kernel-sentinel)\n")
    (home / ".zcode").mkdir(parents=True)
    (home / ".config" / "opencode").mkdir(parents=True)
    env = {"PATH": "/usr/bin:/bin", "AGENTS_HOME": str(root)}
    subprocess.run([sys.executable, str(INSTALL / "sync"), "--root", str(root), "--home", str(home),
                    "--harness", "zcode"], capture_output=True, text=True, env=env)
    strict = subprocess.run([sys.executable, str(INSTALL / "check"), "--root", str(root), "--home", str(home)],
                            capture_output=True, text=True, env=env)
    assert strict.returncode == 1 and json.loads(strict.stdout)["targets_ok"] is True
    soft = subprocess.run([sys.executable, str(INSTALL / "check"), "--root", str(root), "--home", str(home),
                           "--allow-unverified"], capture_output=True, text=True, env=env)
    assert soft.returncode == 0
