#!/usr/bin/env python3
"""launchd-периодика install/check (G.19, круг 5): com.hollywool-agents.check каждые 1800 c.

Sol-P1 (failure semantics): ненулевой код при сбое bootstrap/after + rollback -
plist восстанавливается из бэкапа и прежний юнит поднимается заново; автоматизация
не видит успех после неудачи. AGENTS_HOME попадает в plist из фактического окружения
установщика - литералов пути в коде нет."""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

LABEL = "com.hollywool-agents.check"
INTERVAL = 1800


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True)


def _target() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def plist_content(check_cmd: list[str], env_home: str) -> bytes:
    cfg = {"Label": LABEL,
           "ProgramArguments": check_cmd,
           "EnvironmentVariables": {"AGENTS_HOME": env_home},
           "StartInterval": INTERVAL,
           "RunAtLoad": True,
           "ProcessType": "Background",
           "StandardOutPath": str(Path(env_home) / ".launchd-check.log"),
           "StandardErrorPath": str(Path(env_home) / ".launchd-check.log")}
    return plistlib.dumps(cfg)


def install() -> dict:
    uid = os.getuid()
    target = _target()
    target.parent.mkdir(parents=True, exist_ok=True)
    before = _launchctl("print", f"gui/{uid}/{LABEL}")
    backup = None
    if target.exists():
        backup = target.with_name(f"{target.name}.bak-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")
        shutil.copy2(target, backup)
    was_loaded = before.returncode == 0
    if was_loaded:
        _launchctl("bootout", f"gui/{uid}/{LABEL}")
    tmp = target.with_suffix(".plist.tmp")
    tmp.write_bytes(plist_content([sys.executable, str(Path(__file__).resolve().parent / "check")],
                                  os.environ.get("AGENTS_HOME", str(Path.home() / ".agents"))))
    os.replace(tmp, target)
    boot = _launchctl("bootstrap", f"gui/{uid}", str(target))
    after = _launchctl("print", f"gui/{uid}/{LABEL}")
    if boot.returncode != 0 or after.returncode != 0:  # Sol-P1: rollback при сбое
        if backup is not None and backup.exists():
            shutil.copy2(backup, target)
        elif not was_loaded:
            target.unlink(missing_ok=True)
        if was_loaded:
            _launchctl("bootstrap", f"gui/{uid}", str(target))  # прежний юнит снова в строю
        after = _launchctl("print", f"gui/{uid}/{LABEL}")
    return {"bootstrap_rc": boot.returncode, "after_rc": after.returncode,
            "backup": str(backup) if backup else None,
            "failed": boot.returncode != 0 or after.returncode != 0}


def uninstall() -> dict:
    uid = os.getuid()
    out = _launchctl("bootout", f"gui/{uid}/{LABEL}")
    after = _launchctl("print", f"gui/{uid}/{LABEL}")
    return {"bootout_rc": out.returncode, "print_rc_after": after.returncode}


if __name__ == "__main__":
    import json
    action = sys.argv[1] if len(sys.argv) > 1 else "install"
    res = install() if action == "install" else uninstall()
    print(json.dumps(res, ensure_ascii=False))
    sys.exit(1 if res.get("failed") else 0)  # Sol-P1: неудача видна кодом выхода
