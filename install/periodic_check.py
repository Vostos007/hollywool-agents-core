from __future__ import annotations

import getpass
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SERVICE_NAME = "hollywool-agents-check.service"
TIMER_NAME = "hollywool-agents-check.timer"
LINGER_BACKUP_NAME = ".hollywool-agents-linger-before"
INTERVAL_SEC = 1800


def _load_launchd_check():
    """Импорт соседнего launchd_check по пути файла: пакета install/__init__.py нет."""
    p = Path(__file__).resolve().parent / "launchd_check.py"
    spec = importlib.util.spec_from_file_location("launchd_check", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _agents_home(custom: Path | None = None) -> Path:
    if custom:
        return Path(custom)
    return Path(os.environ.get("AGENTS_HOME", Path.home() / ".agents"))


def systemd_user_dir(custom_dir: Path | None = None) -> Path:
    if custom_dir:
        return Path(custom_dir)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "systemd" / "user"
    return Path.home() / ".config" / "systemd" / "user"


def service_content(repo: Path, agents_home: Path, python: str | None = None,
                    log_file: Path | None = None, home: Path | None = None) -> str:
    py = python or sys.executable
    log = log_file or (agents_home / ".periodic-check.log")
    check_bin = repo / "install" / "check"
    home_arg = f" --home {Path(home).resolve()}" if home else ""
    return f"""[Unit]
Description=Hollywool Agents Canon Periodic Check
After=network.target

[Service]
Type=oneshot
WorkingDirectory={repo.resolve()}
Environment="AGENTS_HOME={agents_home.resolve()}"
ExecStart={py} {check_bin.resolve()} --root {agents_home.resolve()}{home_arg}
StandardOutput=append:{log.resolve()}
StandardError=append:{log.resolve()}

[Install]
WantedBy=default.target
"""


def timer_content(interval_sec: int = INTERVAL_SEC) -> str:
    return f"""[Unit]
Description=Hollywool Agents Canon Periodic Check Timer

[Timer]
OnBootSec=120s
OnUnitActiveSec={interval_sec}s
Unit={SERVICE_NAME}

[Install]
WantedBy=timers.target
"""


def _run_cmd(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def _linger_state() -> dict:
    show = _run_cmd(["loginctl", "show-user", getpass.getuser(), "--property=Linger"])
    return {"enabled": "Linger=yes" in show.stdout, "show": show.stdout.strip(),
            "error": show.stderr.strip() or None}


def ensure_linger() -> dict:
    r = _run_cmd(["loginctl", "enable-linger"])
    state = _linger_state()
    return {"rc": r.returncode, **state,
            "error": state["error"] or r.stderr.strip() or None}


def _last_check_json(log_file: Path, from_offset: int | None = None, scan_tail: int = 65536) -> dict | None:
    """Последний JSON-объект в хвосте лога. install/check печатает json.dumps(..., indent=2) -
    многострочный JSON, построчный разбор его не берёт, поэтому хвост разбирается целиком."""
    if not log_file.exists():
        return None
    raw = log_file.read_bytes()
    if from_offset is not None:
        raw = raw[from_offset:]
    text = raw.decode("utf-8", errors="replace")[-scan_tail:]
    decoder = json.JSONDecoder()
    last_obj = None
    pos = 0
    while pos < len(text):
        brace = text.find("{", pos)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(text[brace:])
        except json.JSONDecodeError:
            pos = brace + 1
            continue
        if isinstance(obj, dict):
            last_obj = obj
        pos = brace + end
    return last_obj


def probe_live_check(agents_home: Path, log_file: Path | None = None) -> dict:
    """Живое доказательство: старт сервиса, последний JSON-объект хвоста лога прогона -
    install/check с ok: true. rc=0 и Result=success доказательством не считаются."""
    lf = Path(log_file) if log_file else (Path(agents_home) / ".periodic-check.log")
    offset = lf.stat().st_size if lf.exists() else 0
    r_start = _run_cmd(["systemctl", "--user", "start", SERVICE_NAME])
    if r_start.returncode != 0:
        return {"live": False, "stage": "start",
                "error": f"systemctl start: {(r_start.stderr or r_start.stdout).strip()}"}
    show = _run_cmd(["systemctl", "--user", "show", SERVICE_NAME, "--property=Result,ExecMainStatus"])
    props: dict[str, str] = {}
    for ln in show.stdout.splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            props[k.strip()] = v.strip()
    parsed = _last_check_json(lf, from_offset=offset)
    if parsed is None:
        return {"live": False, "stage": "check-json", "service_result": props.get("Result"),
                "error": "прогон не записал JSON в лог check"}
    if parsed.get("ok") is True:
        return {"live": True, "tick_status": "live", "service_result": props.get("Result"), "check": parsed}
    return {"live": False, "tick_status": "broken", "service_result": props.get("Result"),
            "check": parsed, "error": f"install/check ответил ok != true: {parsed}"}


def probe_rehearsal_check(repo: Path, agents_home: Path, home: Path,
                          python: str | None = None) -> dict:
    cmd = [python or sys.executable, str(repo / "install" / "check"),
           "--root", str(agents_home), "--home", str(home)]
    env = os.environ.copy()
    env.pop("CODEX_HOME", None)
    env.update({"AGENTS_HOME": str(agents_home), "HOME": str(home)})
    r = subprocess.run(cmd, capture_output=True, text=True, env=env)
    try:
        parsed = json.loads(r.stdout)
    except json.JSONDecodeError:
        return {"live": False, "tick_status": "rehearsal", "error": r.stderr.strip() or "install/check не вернул JSON"}
    if r.returncode or not isinstance(parsed, dict):
        return {"live": False, "tick_status": "rehearsal", "check": parsed,
                "error": r.stderr.strip() or "install/check не вернул объект JSON"}
    if parsed.get("ok") is not True:
        return {"live": False, "tick_status": "rehearsal", "check": parsed,
                "error": r.stderr.strip() or "install/check ответил ok != true"}
    return {"live": False, "tick_status": "rehearsal", "check": parsed}


def install_systemd(repo: Path, agents_home: Path, user_dir: Path | None = None,
                    python: str | None = None, rehearsal: bool = False,
                    home: Path | None = None) -> dict:
    if rehearsal and user_dir is None:
        raise RuntimeError("репетиция требует явного user_dir")
    target_dir = systemd_user_dir(user_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    svc_path = target_dir / SERVICE_NAME
    tmr_path = target_dir / TIMER_NAME
    linger_before = None
    linger_backup = target_dir / LINGER_BACKUP_NAME
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    svc_bak = None
    if svc_path.exists():
        svc_bak = svc_path.with_name(f"{svc_path.name}.bak-{ts}")
        shutil.copy2(svc_path, svc_bak)

    tmr_bak = None
    if tmr_path.exists():
        tmr_bak = tmr_path.with_name(f"{tmr_path.name}.bak-{ts}")
        shutil.copy2(tmr_path, tmr_bak)

    try:
        linger_before = _linger_state()
        tmp_svc = svc_path.with_suffix(".service.tmp")
        tmp_svc.write_text(service_content(repo, agents_home, python=python, home=home), encoding="utf-8")
        tmp_svc.replace(svc_path)

        tmp_tmr = tmr_path.with_suffix(".timer.tmp")
        tmp_tmr.write_text(timer_content(), encoding="utf-8")
        tmp_tmr.replace(tmr_path)
        linger_backup.write_text("yes\n" if linger_before["enabled"] else "no\n", encoding="utf-8")

        if rehearsal:
            probe = probe_rehearsal_check(repo, agents_home, home or Path.home(), python=python)
            if "error" in probe and probe["error"]:
                raise RuntimeError(f"репетиционный прогон install/check не доказан: {probe}")
            return {"ok": True, "backend": "systemd", "rehearsal": True,
                    "service": str(svc_path), "timer": str(tmr_path),
                    "is_active": False, "linger": linger_before["enabled"],
                    "linger_before": linger_before["enabled"],
                    "tick_status": "rehearsal", "check": probe.get("check"),
                    "service_backup": str(svc_bak) if svc_bak else None,
                    "timer_backup": str(tmr_bak) if tmr_bak else None,
                    "linger_backup": str(linger_backup)}

        r_reload = _run_cmd(["systemctl", "--user", "daemon-reload"])
        if r_reload.returncode != 0:
            raise RuntimeError(f"systemctl daemon-reload failed: {r_reload.stderr}")

        r_enable = _run_cmd(["systemctl", "--user", "enable", "--now", TIMER_NAME])
        if r_enable.returncode != 0:
            raise RuntimeError(f"systemctl enable failed: {r_enable.stderr}")

        r_active = _run_cmd(["systemctl", "--user", "is-active", TIMER_NAME])
        is_active = r_active.returncode == 0 and r_active.stdout.strip() == "active"
        if not is_active:
            raise RuntimeError(f"timer is not active after enable: {r_active.stdout.strip()}")

        linger = ensure_linger()
        if not linger["enabled"]:
            raise RuntimeError(f"loginctl enable-linger не применился: {linger}")

        probe = probe_live_check(agents_home)
        if not probe.get("live"):
            raise RuntimeError(f"живой прогон install/check не доказан: {probe}")

        return {
            "ok": True,
            "backend": "systemd",
            "service": str(svc_path),
            "timer": str(tmr_path),
            "is_active": True,
            "linger": True,
            "linger_before": linger_before["enabled"],
            "tick_status": "live",
            "check": probe.get("check"),
            "service_backup": str(svc_bak) if svc_bak else None,
            "timer_backup": str(tmr_bak) if tmr_bak else None,
            "linger_backup": str(linger_backup),
        }
    except Exception as e:
        if not rehearsal:
            try:
                _run_cmd(["systemctl", "--user", "disable", "--now", TIMER_NAME])
            except OSError:
                pass
        if svc_bak and svc_bak.exists():
            shutil.copy2(svc_bak, svc_path)
        elif svc_path.exists():
            svc_path.unlink(missing_ok=True)

        if tmr_bak and tmr_bak.exists():
            shutil.copy2(tmr_bak, tmr_path)
        elif tmr_path.exists():
            tmr_path.unlink(missing_ok=True)
        linger_backup.unlink(missing_ok=True)
        if svc_bak:
            svc_bak.unlink(missing_ok=True)
        if tmr_bak:
            tmr_bak.unlink(missing_ok=True)

        if not rehearsal:
            try:
                _run_cmd(["systemctl", "--user", "daemon-reload"])
            except OSError:
                pass
        if not rehearsal and linger_before and not linger_before["enabled"]:
            _run_cmd(["loginctl", "disable-linger"])
        return {"ok": False, "backend": "systemd", "error": str(e), "rolled_back": True}


def uninstall_systemd(user_dir: Path | None = None, rehearsal: bool = False,
                      linger_before: bool | None = None) -> dict:
    target_dir = systemd_user_dir(user_dir)
    svc_path = target_dir / SERVICE_NAME
    tmr_path = target_dir / TIMER_NAME
    linger_backup = target_dir / LINGER_BACKUP_NAME
    if linger_before is None and linger_backup.exists():
        linger_before = linger_backup.read_text(encoding="utf-8").strip() == "yes"

    if not rehearsal:
        _run_cmd(["systemctl", "--user", "disable", "--now", TIMER_NAME])
    tmr_removed = False
    svc_removed = False
    if tmr_path.exists():
        tmr_path.unlink()
        tmr_removed = True
    if svc_path.exists():
        svc_path.unlink()
        svc_removed = True
    linger_backup.unlink(missing_ok=True)

    if not rehearsal:
        _run_cmd(["systemctl", "--user", "daemon-reload"])
        if linger_before is False:
            _run_cmd(["loginctl", "disable-linger"])
    return {"ok": True, "backend": "systemd",
            "timer_removed": tmr_removed, "service_removed": svc_removed,
            "rehearsal": rehearsal, "linger_restored": (not rehearsal) and linger_before is not None}


def status_systemd(agents_home: Path, user_dir: Path | None = None) -> dict:
    """Пассивный статус: is-active, linger и последний JSON check из лога.
    Живой прогон - probe_live_check (например, сразу после install)."""
    r_active = _run_cmd(["systemctl", "--user", "is-active", TIMER_NAME])
    is_active = r_active.returncode == 0 and r_active.stdout.strip() == "active"
    show = _run_cmd(["loginctl", "show-user", getpass.getuser(), "--property=Linger"])
    last = _last_check_json(Path(agents_home) / ".periodic-check.log")
    return {"backend": "systemd", "is_active": is_active,
            "linger": "Linger=yes" in show.stdout,
            "last_check_ok": (last or {}).get("ok"), "last_check": last}


def install(apply_launchctl: bool = False, systemd_dir: Path | None = None,
            agents_home: Path | None = None, rehearsal: bool = False,
            home: Path | None = None) -> dict:
    repo = Path(__file__).resolve().parent.parent
    agents_root = _agents_home(agents_home)
    if sys.platform == "darwin":
        if rehearsal or home is not None or agents_home is not None or systemd_dir is not None:
            raise NotImplementedError("репетиция и изолированные пути не поддержаны на launchd")
        if not apply_launchctl:
            raise RuntimeError("На macOS вызов launchctl из агентов запрещён владельцем. Требуется флаг --apply-launchctl.")
        return _load_launchd_check().install()
    if sys.platform.startswith("linux"):
        return install_systemd(repo, agents_root, user_dir=systemd_dir,
                              rehearsal=rehearsal, home=home or Path.home())
    raise NotImplementedError(f"Неподдерживаемая платформа: {sys.platform}")


def uninstall(apply_launchctl: bool = False, systemd_dir: Path | None = None,
              rehearsal: bool = False, linger_before: bool | None = None) -> dict:
    if sys.platform == "darwin":
        if rehearsal or systemd_dir is not None or linger_before is not None:
            raise NotImplementedError("изолированный uninstall не поддержан на launchd")
        if not apply_launchctl:
            raise RuntimeError("На macOS вызов launchctl из агентов запрещён владельцем. Требуется флаг --apply-launchctl.")
        return _load_launchd_check().uninstall()
    if sys.platform.startswith("linux"):
        return uninstall_systemd(user_dir=systemd_dir, rehearsal=rehearsal, linger_before=linger_before)
    raise NotImplementedError(f"Неподдерживаемая платформа: {sys.platform}")


def status(apply_launchctl: bool = False, systemd_dir: Path | None = None,
          agents_home: Path | None = None, rehearsal: bool = False) -> dict:
    home = _agents_home(agents_home)
    if sys.platform == "darwin":
        if rehearsal or systemd_dir is not None or agents_home is not None:
            raise NotImplementedError("изолированный status не поддержан на launchd")
        LC = _load_launchd_check()
        res = LC._launchctl("print", f"gui/{os.getuid()}/{LC.LABEL}")
        return {"backend": "launchd", "print_rc": res.returncode,
                "state_running": "state = running" in (res.stdout or "")}
    if sys.platform.startswith("linux"):
        result = status_systemd(home, user_dir=systemd_dir)
        if rehearsal:
            result["rehearsal"] = True
        return result
    raise NotImplementedError(f"Неподдерживаемая платформа: {sys.platform}")
