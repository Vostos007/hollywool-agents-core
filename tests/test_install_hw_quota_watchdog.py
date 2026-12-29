"""Тесты orchestration/systemd-user/install_hw_quota_watchdog.sh без root.

Установщик копирует юниты в подменённый XDG_CONFIG_HOME, проверяет настоящую
цель ExecStart из нашего service-файла (%h → домашний каталог из passwd,
тесты подменяют его HW_QUOTA_WATCHDOG_TEST_HOME; расхождение $HOME с passwd
без подмены — отказ, ревью job-20261229T182739-28a846, п.2) и что цель —
читаемый обычный файл (режим 000 — отказ); отказывается перезаписывать
существующие записи без строки managed-by — включая маски /dev/null,
висячие и любые симлинки и не-файлы (ревью job-20261229T160935-7b80cf, п.2).
"""

import os
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
UNITS = ROOT / "orchestration" / "systemd-user"
INSTALLER = UNITS / "install_hw_quota_watchdog.sh"
SERVICE = UNITS / "hw-quota-watchdog.service"
TIMER = UNITS / "hw-quota-watchdog.timer"
MANAGED = "# managed-by: hollywool-agents hw-quota-watchdog"
NAMES = ("hw-quota-watchdog.service", "hw-quota-watchdog.timer")


def run(home, args=(), env_extra=None, override_home=True):
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    env["XDG_STATE_HOME"] = str(home / ".local" / "state")
    # тестовая подмена passwd-дома (круг 3, п.2): в бою %h раскрывается по passwd
    if override_home:
        env["HW_QUOTA_WATCHDOG_TEST_HOME"] = str(home)
    else:
        env.pop("HW_QUOTA_WATCHDOG_TEST_HOME", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["/bin/sh", str(INSTALLER), *args], env=env,
                          capture_output=True, text=True, timeout=60)


def world(tmp_path, *, checkout=True):
    home = tmp_path / "home"
    home.mkdir()
    repo = home / "Dev" / "hollywool-agents"
    (repo / "tools" / "hw-run").mkdir(parents=True)
    if checkout:
        (repo / "tools" / "hw-run" / "hw_quota_watchdog.py").write_text("# сторож\n")
    return home


def dest(home):
    return home / ".config" / "systemd" / "user"


def unit_text(name):
    return (UNITS / name).read_text(encoding="utf-8")


def test_units_carry_managed_header():
    for name in NAMES:
        assert any(line == MANAGED for line in unit_text(name).splitlines()), name


def test_service_path_includes_local_bin():
    # PATH юнита содержит %h/.local/bin (orca там), как hw-night-verdict.service
    assert "Environment=PATH=%h/.local/bin:" in unit_text("hw-quota-watchdog.service")


def test_installs_units_and_state_dir(tmp_path):
    home = world(tmp_path)
    proc = run(home)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for name in NAMES:
        assert (dest(home) / name).read_text(encoding="utf-8") == unit_text(name)
        assert ((dest(home) / name).stat().st_mode & 0o777) == 0o644
    state = home / ".local" / "state" / "hw-run" / "quota-watchdog"
    assert state.is_dir() and (state.stat().st_mode & 0o777) == 0o700
    # инструкция про включение таймера — только после успешной проверки цели
    assert "systemctl --user enable --now hw-quota-watchdog.timer" in proc.stdout


def test_validates_execstart_target_not_env_override(tmp_path):
    # валидируется путь из ExecStart юнита (%h → $HOME), а не переменная окружения:
    # подмена HW_QUOTA_WATCHDOG_CHECKOUT с существующим скриптом не отменяет отказ
    home = world(tmp_path, checkout=False)
    decoy = tmp_path / "decoy-checkout"
    (decoy / "tools" / "hw-run").mkdir(parents=True)
    (decoy / "tools" / "hw-run" / "hw_quota_watchdog.py").write_text("#!/bin/sh\nexit 0\n")
    proc = run(home, env_extra={"HW_QUOTA_WATCHDOG_CHECKOUT": str(decoy)})
    assert proc.returncode == 1
    assert "ОТКАЗ" in proc.stderr and str(decoy) not in proc.stderr
    assert not dest(home).exists()


def test_second_run_over_identical_units_ok(tmp_path):
    home = world(tmp_path)
    assert run(home).returncode == 0
    proc = run(home)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_refuses_foreign_existing_unit(tmp_path):
    home = world(tmp_path)
    dest(home).mkdir(parents=True)
    foreign = "# чужой таймер без метки\n[Unit]\nDescription=не наш\n"
    (dest(home) / "hw-quota-watchdog.timer").write_text(foreign, encoding="utf-8")
    proc = run(home)
    assert proc.returncode == 1
    assert "ОТКАЗ" in proc.stderr and "managed-by" in proc.stderr
    assert (dest(home) / "hw-quota-watchdog.timer").read_text(encoding="utf-8") == foreign
    assert not (dest(home) / "hw-quota-watchdog.service").exists()


def test_refuses_devnull_mask(tmp_path):
    # маска юнита: симлинк на /dev/null — отказ, маску не перезаписываем
    home = world(tmp_path)
    dest(home).mkdir(parents=True)
    (dest(home) / "hw-quota-watchdog.service").symlink_to("/dev/null")
    proc = run(home)
    assert proc.returncode == 1
    assert "ОТКАЗ" in proc.stderr and "симлинк" in proc.stderr
    assert (dest(home) / "hw-quota-watchdog.service").is_symlink()
    assert not (dest(home) / "hw-quota-watchdog.timer").exists()


def test_refuses_dangling_symlink(tmp_path):
    # висячий симлинк в месте юнита: -e его не видит, но -L — да; отказ
    home = world(tmp_path)
    dest(home).mkdir(parents=True)
    (dest(home) / "hw-quota-watchdog.timer").symlink_to("nowhere.timer")
    proc = run(home)
    assert proc.returncode == 1
    assert "ОТКАЗ" in proc.stderr and "симлинк" in proc.stderr
    assert (dest(home) / "hw-quota-watchdog.timer").is_symlink()
    assert not (dest(home) / "hw-quota-watchdog.service").exists()


def test_refuses_symlink_even_to_identical_unit(tmp_path):
    # симлинк на наш же актуальный файл — всё равно симлинк, не перезаписываем
    home = world(tmp_path)
    dest(home).mkdir(parents=True)
    assert run(home).returncode == 0
    real = dest(home) / "hw-quota-watchdog.service"
    backup = tmp_path / "backup.service"
    backup.write_text(real.read_text(encoding="utf-8"), encoding="utf-8")
    real.unlink()
    real.symlink_to(backup)
    proc = run(home)
    assert proc.returncode == 1
    assert "симлинк" in proc.stderr
    assert (dest(home) / "hw-quota-watchdog.service").is_symlink()


def test_refuses_non_regular_existing_entry(tmp_path):
    # существующая запись — не файл и не симлинк (каталог): отказ
    home = world(tmp_path)
    (dest(home) / "hw-quota-watchdog.service").mkdir(parents=True)
    proc = run(home)
    assert proc.returncode == 1
    assert "ОТКАЗ" in proc.stderr and "не обычный файл" in proc.stderr
    assert (dest(home) / "hw-quota-watchdog.service").is_dir()


def test_overwrites_own_outdated_unit(tmp_path):
    home = world(tmp_path)
    dest(home).mkdir(parents=True)
    (dest(home) / "hw-quota-watchdog.timer").write_text(
        f"{MANAGED}\n[Unit]\nDescription=устаревший\n", encoding="utf-8")
    proc = run(home)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (dest(home) / "hw-quota-watchdog.timer").read_text(encoding="utf-8") == unit_text(
        "hw-quota-watchdog.timer")


def test_refuses_missing_checkout_target(tmp_path):
    # цели ExecStart (%h/Dev/hollywool-agents/...) нет на месте — отказ
    home = world(tmp_path, checkout=False)
    proc = run(home)
    assert proc.returncode == 1
    assert "ОТКАЗ" in proc.stderr
    assert not dest(home).exists()
    assert "enable --now" not in proc.stdout   # инструкцию к включению не печатаем


def test_rejects_home_passwd_mismatch(tmp_path):
    # $HOME расходится с домом из passwd: юнит systemd --user запустит цель из
    # passwd, а проверка из $HOME лгала бы — отказ без тестовой подмены
    # (ревью job-20261229T182739-28a846, п.2)
    home = world(tmp_path)
    proc = run(home, override_home=False)
    assert proc.returncode == 1
    assert "ОТКАЗ" in proc.stderr and "passwd" in proc.stderr
    assert str(home) in proc.stderr
    assert not dest(home).exists()
    assert "enable --now" not in proc.stdout


def test_rejects_unreadable_execstart_target(tmp_path):
    # цель ExecStart — обычный файл, но режим 000 (не читается): такт юнита не
    # прочитает именно этот файл — отказ (ревью job-20261229T182739-28a846, п.2)
    if os.geteuid() == 0:
        pytest.skip("root читает файлы с любыми правами")
    home = world(tmp_path)
    (home / "Dev" / "hollywool-agents" / "tools" / "hw-run"
     / "hw_quota_watchdog.py").chmod(0o000)
    proc = run(home)
    assert proc.returncode == 1
    assert "ОТКАЗ" in proc.stderr and "не читается" in proc.stderr
    assert not dest(home).exists()
    assert "enable --now" not in proc.stdout


def test_allow_missing_target_warns_but_installs(tmp_path):
    home = world(tmp_path, checkout=False)
    proc = run(home, ("--allow-missing-target",))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ВНИМАНИЕ" in proc.stderr
    assert (dest(home) / "hw-quota-watchdog.service").exists()


def test_rejects_unknown_argument(tmp_path):
    home = world(tmp_path)
    proc = run(home, ("--bogus",))
    assert proc.returncode == 2
