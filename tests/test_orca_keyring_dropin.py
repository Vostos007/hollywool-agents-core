"""Тесты root-scripts/orca-keyring-unlock-dropin.sh с подменой цели и systemctl.

Ни root, ни настоящих юнитов: HW_TARGET_ROOT указывает во временный каталог,
HW_SYSTEMCTL — на фейковый systemctl, пишущий вызовы в журнал. Проверяются
контракт hw-root-apply: сухой прогон без изменений, apply с проверкой чтением,
идемпотентность, точная строка-заголовок managed-by (не подстрока и только
ПЕРВОЙ строкой файла, байт-в-байт), обычный непустой файл базового юнита,
доверенные каталоги
(свой владелец, не записываем группой/остальными), отказ на симлинках,
не-файлах, чужом drop-in и ошибке systemctl, права 0755/0644 под umask 077,
root-прогон игнорирует подмены окружения (ревью job-20261229T154504, п.2)
и безопасный откат из доков (ревью job-20261229T160935-7b80cf, п.3;
ревью job-20261229T182739-28a846, круг 3: доверие каталогов, обычный файл,
байт-точная первая строка, непустой базовый юнит, NUL в первой строке;
ревью job-20261229T190024-40428f, круг 4: откат одной командой bash -ec
с доверием каталогов uid-0/022 и «актуален» по cmp байт-в-байт — NUL
в теле не признаётся текущим;
ревью job-20261229T192008-e73fc0, P3: откат проверяет и сам файл F —
владелец uid 0, без записи для группы/остальных, до чтения первой строки).
"""

import os
import pathlib
import re
import shutil
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "root-scripts" / "orca-keyring-unlock-dropin.sh"
README = ROOT / "root-scripts" / "README.md"

UNIT = "orca-keyring-unlock.service"
MANAGED = "# managed-by: hollywool-agents orca-keyring-unlock-dropin"
CONF = f"""{MANAGED}
[Unit]
# HW_ORCA_KEYRING_DROPIN_v1 — автоперезапуск юнита разблокировки keyring (30.12.2026):
# сбой разблокировки больше не гасит юнит насовсем, показатели Orca не выпадают молча.
# RestartSec=10 гасит темп повторов; StartLimitIntervalSec=0 — чтобы редкий crash-loop
# не отключил восстановление насовсем (ревью job-20261229T160935-7b80cf, п.3).
StartLimitIntervalSec=0

[Service]
Restart=on-failure
RestartSec=10
ExecStart=
ExecStart=/bin/sh -ec "exec /usr/bin/gnome-keyring-daemon --replace --foreground --components=secrets --control-directory=/run/user/997/keyring --unlock < %d/orca-login"
"""

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
[ "${FAKE_RELOAD_FAIL:-}" = "1" ] && exit 1
exit 0
"""


def run(script_root, args=(), *, path_prefix=None, env_extra=None):
    env = dict(os.environ)
    env["HW_TARGET_ROOT"] = str(script_root)
    env["HW_SYSTEMCTL"] = str(script_root / "fake-systemctl")
    env["FAKE_LOG"] = str(script_root / "reload.log")
    if path_prefix:
        env["PATH"] = f"{path_prefix}:{env['PATH']}"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["bash", str(SCRIPT), *args], env=env,
                          capture_output=True, text=True, timeout=60)


def world(tmp_path, *, unit=True):
    root = tmp_path / "etc"
    root.mkdir()
    (root / "fake-systemctl").write_text(FAKE_SYSTEMCTL)
    (root / "fake-systemctl").chmod(0o755)
    if unit:
        (root / UNIT).write_text("[Unit]\nDescription=fake\n")
    return root


def dropin(root):
    return root / (UNIT + ".d") / "10-restart-replace.conf"


def reloads(root):
    log = root / "reload.log"
    return log.read_text().splitlines() if log.exists() else []


def fake_stat_bin(path, answers):
    """Фейковый stat: для точных вызовов (путь, формат) отдаёт заготовку, остальное —
    настоящему stat (владельца каталога без root подменить иначе нельзя)."""
    real = shutil.which("stat")
    cases = "\n".join(
        f'[ "$*" = "-c {fmt} {target}" ] && echo {value} && exit 0'
        for target, fmt, value in answers)
    path.write_text(f"#!/usr/bin/env bash\n{cases}\nexec {real} \"$@\"\n",
                    encoding="utf-8")
    path.chmod(0o755)


def test_dry_run_changes_nothing(tmp_path):
    root = world(tmp_path)
    proc = run(root)
    assert proc.returncode == 0
    assert dropin(root).exists() is False
    assert reloads(root) == []
    assert "сухой прогон" in proc.stdout


def test_apply_writes_conf_and_verifies(tmp_path):
    root = world(tmp_path)
    proc = run(root, ("--apply",))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert dropin(root).read_text() == CONF
    assert not dropin(root).is_symlink()
    assert (dropin(root).stat().st_mode & 0o777) == 0o644
    assert (dropin(root).parent.stat().st_mode & 0o777) == 0o755
    assert reloads(root) == ["daemon-reload"]
    assert "OK" in proc.stdout


def test_apply_idempotent(tmp_path):
    root = world(tmp_path)
    first = run(root, ("--apply",))
    before = dropin(root).read_text()
    second = run(root, ("--apply",))
    assert first.returncode == 0 and second.returncode == 0
    assert dropin(root).read_text() == before == CONF
    assert reloads(root).count("daemon-reload") == 2


def test_apply_updates_own_outdated_dropin(tmp_path):
    root = world(tmp_path)
    d = dropin(root)
    d.parent.mkdir()
    d.write_text(f"{MANAGED}\n[Service]\nRestart=no\n")
    proc = run(root, ("--apply",))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert d.read_text() == CONF


def test_refuses_loose_marker_without_exact_header(tmp_path):
    # подстрока-заголовок и старый маркер v1 без точной строки — чужой файл, отказ
    root = world(tmp_path)
    d = dropin(root)
    d.parent.mkdir()
    d.write_text("# префикс managed-by: hollywool-agents orca-keyring-unlock-dropin суффикс\n"
                 "# HW_ORCA_KEYRING_DROPIN_v1\n[Service]\nRestart=always\n")
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert d.read_text().startswith("# префикс")
    assert reloads(root) == []


def test_refuses_exact_marker_not_on_first_line(tmp_path):
    # точная строка managed-by, но не первой строкой файла — чужой файл, отказ
    # (ревью job-20261229T160935-7b80cf, п.3: маркер читается строго с первой строки)
    root = world(tmp_path)
    d = dropin(root)
    d.parent.mkdir()
    foreign = f"[Service]\n{MANAGED}\nRestart=always\n"
    d.write_text(foreign)
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert d.read_text() == foreign
    assert reloads(root) == []


def test_recognises_own_outdated_dropin_only_by_first_line(tmp_path):
    # первая строка — наша: «наш (устарел)» даже при другом теле; обновляется
    root = world(tmp_path)
    d = dropin(root)
    d.parent.mkdir()
    d.write_text(f"{MANAGED}\n[Service]\nRestart=no\n")
    proc = run(root)          # сухой прогон распознаёт состояние
    assert proc.returncode == 0
    assert "наш (устарел)" in proc.stdout


def test_refuses_nul_in_first_line_of_dropin(tmp_path):
    # NUL в первой строке: подстановка $(head -n 1 ...) выкидывала бы NUL и
    # признавала файл нашим; сверка байт-в-байт (cmp) видит подмену — чужой,
    # FAIL без перезаписи (ревью job-20261229T182739-28a846, п.5)
    root = world(tmp_path)
    d = dropin(root)
    d.parent.mkdir()
    foreign = (MANAGED + "\0\n[Service]\nRestart=always\n").encode()
    d.write_bytes(foreign)
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert d.read_bytes() == foreign
    assert reloads(root) == []


def test_nul_inside_managed_line_is_foreign_not_current(tmp_path):
    # круг 4 (ревью job-20261229T190024-40428f, п.4): файл — ожидаемый текст плюс
    # встроенный NUL в первой строке; старая проверка «актуален» шла через
    # $(cat ...) — подстановка выкидывала NUL и признавала файл текущим.
    # Теперь сначала байт-точная первая строка (cmp), затем полное сравнение
    # файла с ожидаемыми байтами (cmp): NUL виден — «чужой», не «актуален»
    root = world(tmp_path)
    d = dropin(root)
    d.parent.mkdir()
    foreign = (MANAGED[:11] + "\0" + MANAGED[11:] + "\n"
               + CONF.split("\n", 1)[1]).encode()
    d.write_bytes(foreign)
    proc = run(root)
    assert proc.returncode == 0
    assert "чужой" in proc.stdout and "актуален" not in proc.stdout
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert d.read_bytes() == foreign
    assert reloads(root) == []


def test_nul_in_untouched_body_is_not_current(tmp_path):
    # круг 4 (п.4): NUL в теле при верной первой строке — «наш (устарел)»,
    # не «наш (актуален)»: проверка чтением после apply не может быть обманута
    # файлом, который равен CONF только после выбрасывания NUL подстановкой
    root = world(tmp_path)
    d = dropin(root)
    d.parent.mkdir()
    d.write_bytes(CONF.encode() + b"\0")
    proc = run(root)
    assert proc.returncode == 0
    assert "наш (устарел)" in proc.stdout and "актуален" not in proc.stdout


def test_refuses_symlinked_dropin_dir(tmp_path):
    root = world(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / (UNIT + ".d")).symlink_to(outside)
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert not dropin(root).exists()
    assert reloads(root) == []


def test_refuses_symlinked_conf(tmp_path):
    root = world(tmp_path)
    outside = tmp_path / "victim.conf"
    outside.write_text("sacrifice\n")
    d = root / (UNIT + ".d")
    d.mkdir()
    (d / "10-restart-replace.conf").symlink_to(outside)
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert outside.read_text() == "sacrifice\n"  # запись не прошла сквозь симлинк


def test_refuses_non_regular_conf(tmp_path):
    # FIFO вместо файла: чтение через cat зависло бы, отказ до него
    root = world(tmp_path)
    d = dropin(root)
    d.parent.mkdir()
    os.mkfifo(d)
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert reloads(root) == []


def test_refuses_group_writable_dropin_dir(tmp_path):
    root = world(tmp_path)
    d = dropin(root)
    d.parent.mkdir()
    d.parent.chmod(0o770)
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert not d.exists()
    assert reloads(root) == []


def test_refuses_world_writable_target_root(tmp_path):
    root = world(tmp_path)
    root.chmod(0o777)
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert reloads(root) == []


def test_refuses_foreign_dropin(tmp_path):
    root = world(tmp_path)
    d = dropin(root)
    d.parent.mkdir()
    d.write_text("# чужой drop-in, маркера нет\n[Service]\nRestart=always\n")
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert d.read_text() == "# чужой drop-in, маркера нет\n[Service]\nRestart=always\n"
    assert reloads(root) == []


def test_refuses_missing_unit(tmp_path):
    root = world(tmp_path, unit=False)
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert not dropin(root).exists()


def test_refuses_symlinked_unit(tmp_path):
    root = world(tmp_path, unit=False)
    outside = tmp_path / "elsewhere.service"
    outside.write_text("[Unit]\n")
    (root / UNIT).symlink_to(outside)
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert not dropin(root).exists()


def test_refuses_non_regular_base_unit_fifo(tmp_path):
    # базовый юнит — FIFO: не симлинк и не обычный файл, отказ до чтения/записи
    root = world(tmp_path, unit=False)
    os.mkfifo(root / UNIT)
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert not dropin(root).exists()


def test_refuses_directory_as_base_unit(tmp_path):
    root = world(tmp_path, unit=False)
    (root / UNIT).mkdir()
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert not dropin(root).exists()


def test_refuses_zero_byte_base_unit(tmp_path):
    # пустой базовый юнит (0 байт): systemd считает пустой файл юнита маской —
    # расширять нечего (ревью job-20261229T182739-28a846, п.3)
    root = world(tmp_path, unit=False)
    (root / UNIT).write_text("")
    proc = run(root, ("--apply",))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout and "пуст" in proc.stdout
    assert not dropin(root).exists()
    assert reloads(root) == []


def test_refuses_foreign_owned_target_root(tmp_path):
    # корень юнитов принадлежит чужому uid (без root подменяем только stat), отказ
    root = world(tmp_path)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_stat_bin(fakebin / "stat", [(str(root), "%u", "4242")])
    proc = run(root, ("--apply",), path_prefix=str(fakebin))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout and "4242" in proc.stdout
    assert not dropin(root).exists()
    assert reloads(root) == []


def test_refuses_foreign_owned_dropin_dir(tmp_path):
    # каталог drop-in принадлежит чужому uid — отказ, не пишем в чужой каталог
    root = world(tmp_path)
    d = dropin(root)
    d.parent.mkdir()
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    fake_stat_bin(fakebin / "stat", [(str(d.parent), "%u", "4242")])
    proc = run(root, ("--apply",), path_prefix=str(fakebin))
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout and "4242" in proc.stdout
    assert not d.exists()
    assert reloads(root) == []


def test_fails_when_daemon_reload_fails(tmp_path):
    root = world(tmp_path)
    proc = run(root, ("--apply",))
    assert proc.returncode == 0
    env = dict(os.environ, HW_TARGET_ROOT=str(root),
               HW_SYSTEMCTL=str(root / "fake-systemctl"),
               FAKE_LOG=str(root / "reload.log"), FAKE_RELOAD_FAIL="1")
    proc = subprocess.run(["bash", str(SCRIPT), "--apply"], env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 1
    assert "FAIL" in proc.stdout
    assert dropin(root).exists()  # файл стоит, но результат не назван успешным


def test_rejects_extra_arguments(tmp_path):
    root = world(tmp_path)
    proc = run(root, ("--apply", "extra"))
    assert proc.returncode == 2


def test_header_carries_rollback():
    lines = SCRIPT.read_text().splitlines()
    head = "\n".join(lines[:next(i for i, line in enumerate(lines)
                               if not line.startswith("#"))])
    assert "Откат" in head
    # круг 4 (ревью job-20261229T190024-40428f, п.1): откат — ОДНА команда
    # sudo bash -ec, все проверки и удаления внутри корневого прогона с errexit;
    # отдельных sudo rm / sudo rmdir / sudo systemctl больше нет
    assert "sudo bash -ec" in head
    assert "sudo rm" not in head and "sudo systemctl" not in head
    assert "sudo rmdir" not in head
    # каталоги: настоящие (-d и не симлинк), владелец uid 0, маска 022 — до rm;
    # каждая проверка — отдельная команда: errexit игнорирует отказ первого
    # операнда AND-списка, [ x ] && [ y ] пропустил бы чужой uid
    assert '[ -d "$d" ]' in head and '[ ! -L "$d" ]' in head
    assert '&& [ ! -L "$d" ]' not in head
    assert 'stat -c "%u %a"' in head
    assert '[ "$1" -eq 0 ]' in head and "8#022" in head
    assert '&& [ $((8#$2' not in head
    # файл: обычный, не симлинк, владелец uid 0 и без записи группе/миру (P3
    # ревью job-20261229T192008-e73fc0) — до чтения первой строки, байт-в-байт
    # наша (cmp, не grep)
    assert '[ -f "$F" ]' in head and '[ ! -L "$F" ]' in head
    assert '&& [ ! -L "$F" ]' not in head
    assert 'stat -c "%u %a" "$F"' in head
    assert "head -n 1" in head and "cmp -s" in head
    assert "grep -qx" not in head
    # только наш файл: rm --, рекурсивных удалений нет
    assert 'rm -- "$F"' in head
    assert "rm -r" not in head
    # rm прежде rmdir, rmdir прежде daemon-reload/restart (внутри сниппета)
    snippet = head[head.index("sudo bash -ec"):]
    # P3: stat владельца/прав F прежде чтения первой строки
    assert snippet.index('stat -c "%u %a" "$F"') < snippet.index('head -n 1 "$F"')
    assert snippet.index('rm -- "$F"') < snippet.index('rmdir "$S"')
    assert snippet.index('rmdir "$S"') < snippet.index("systemctl daemon-reload")
    assert "restart orca-keyring-unlock.service" in head


def test_readme_rollback_is_guarded():
    # круг 4 (ревью job-20261229T190024-40428f, п.1): README описывает тот же
    # безопасный откат ОДНОЙ командой sudo bash -ec: доверие каталогов
    # (настоящий каталог, не симлинк, uid 0, маска 022), обычный не-симлинк
    # файл и байт-точная первая строка (cmp) — до rm; чужой не трогаем.
    # Каждая проверка — отдельная команда: errexit не видит отказ первого
    # операнда AND-списка, [ x ] && [ y ] пропустил бы чужой uid
    section = README.read_text(encoding="utf-8").split("orca-keyring-unlock-dropin.sh")[1]
    assert "sudo bash -ec" in section
    assert "sudo rm" not in section and "sudo systemctl" not in section
    assert "sudo rmdir" not in section
    assert '[ -d "$d" ]' in section and '[ ! -L "$d" ]' in section
    assert '&& [ ! -L "$d" ]' not in section
    assert 'stat -c "%u %a"' in section
    assert '[ "$1" -eq 0 ]' in section and "8#022" in section
    assert '&& [ $((8#$2' not in section
    # файл: обычный, не симлинк, владелец uid 0 и без записи группе/миру (P3
    # ревью job-20261229T192008-e73fc0) — до чтения первой строки (cmp)
    assert '[ -f "$F" ]' in section and '[ ! -L "$F" ]' in section
    assert '&& [ ! -L "$F" ]' not in section
    assert 'stat -c "%u %a" "$F"' in section
    assert "head -n 1" in section and "cmp -s" in section
    assert "grep -qx" not in section
    assert 'rm -- "$F"' in section
    assert "rm -r" not in section
    snippet = section[section.index("sudo bash -ec"):]
    # P3: stat владельца/прав F прежде чтения первой строки
    assert snippet.index('stat -c "%u %a" "$F"') < snippet.index('head -n 1 "$F"')
    assert snippet.index('rm -- "$F"') < snippet.index('rmdir "$S"')
    assert snippet.index('rmdir "$S"') < snippet.index("systemctl daemon-reload")
    assert "restart orca-keyring-unlock.service" in section


def _rollback_snippet(root):
    """Тело bash -ec из блока отката README, с путями на временный корень."""
    text = README.read_text(encoding="utf-8")
    block = re.search(r"```bash\n(sudo bash -ec '\n.*?)\n'\n```", text, re.S).group(1)
    return block[len("sudo bash -ec '"):].replace("/etc/systemd/system", str(root))


def _run_rollback(base, *, conf, root_stat="0 755", dir_stat="0 755",
                  conf_stat="0 644", symlink_dir=False):
    """Погнать сниппет отката из README на воображаемом корне: фейковые stat
    (владелец/права каталогов и файла F) и systemctl, результат — (proc,
    conf-путь, лог)."""
    root = base / "etc"
    root.mkdir(parents=True)
    dropin_dir = root / (UNIT + ".d")
    if symlink_dir:
        outside = base / "outside"
        outside.mkdir()
        dropin_dir.symlink_to(outside)
    else:
        dropin_dir.mkdir()
    fakebin = base / "fakebin"
    fakebin.mkdir()
    (fakebin / "systemctl").write_text(FAKE_SYSTEMCTL)
    (fakebin / "systemctl").chmod(0o755)
    conf_path = dropin_dir / "10-restart-replace.conf"
    fake_stat_bin(fakebin / "stat", [(str(root), "%u %a", root_stat),
                                      (str(dropin_dir), "%u %a", dir_stat),
                                      (str(conf_path), "%u %a", conf_stat)])
    if conf is not None and not symlink_dir:
        conf_path.write_bytes(conf if isinstance(conf, bytes) else conf.encode())
    env = dict(os.environ,
               PATH=f"{fakebin}{os.pathsep}{os.environ['PATH']}",
               FAKE_LOG=str(base / "rollback.log"))
    proc = subprocess.run(["bash", "-ec", _rollback_snippet(root)], env=env,
                          capture_output=True, text=True, timeout=60)
    log = (base / "rollback.log").read_text().splitlines() \
        if (base / "rollback.log").exists() else []
    return proc, conf_path, log


def test_readme_rollback_snippet_removes_only_managed_dropin(tmp_path):
    # круг 4 (п.1): сниппет отката из README работает как написан — наш файл
    # снимается (rm --, пустой каталог, затем daemon-reload и restart)
    proc, conf, log = _run_rollback(tmp_path / "ok", conf=CONF)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not conf.exists()
    assert not conf.parent.exists()
    assert log == ["daemon-reload", "restart orca-keyring-unlock.service"]


def test_readme_rollback_snippet_refuses_any_distrust(tmp_path):
    # круг 4 (п.1): неувязка доверия на любом шаге — ничего не удаляется и
    # systemctl не зовётся. Чужой uid каталога — регрессия AND-списка:
    # [ "$(id)" = 0 ] && [ маска ] не останавливала бы errexit (отказ первого
    # операнда AND-списка им игнорируется), потому каждая проверка — отдельная
    # команда
    cases = {
        "чужой файл": dict(conf="# чужой drop-in\n"),
        "NUL в первой строке": dict(conf=(MANAGED + "\0\n[Service]\n").encode()),
        "файла нет": dict(conf=None),
        "симлинк-каталог drop-in": dict(conf=CONF, symlink_dir=True),
        "каталог группо-записываем": dict(conf=CONF, dir_stat="0 775"),
        "каталог чужого uid": dict(conf=CONF, dir_stat="4242 755"),
        "корень чужого uid": dict(conf=CONF, root_stat="4242 755"),
        # P3 ревью job-20261229T192008-e73fc0: недоверие к самому файлу F —
        # чужой владелец либо запись для группы/остальных — тоже отказ
        "файл чужого uid": dict(conf=CONF, conf_stat="4242 644"),
        "файл группо-записываем": dict(conf=CONF, conf_stat="0 664"),
        "файл мирно-записываем": dict(conf=CONF, conf_stat="0 646"),
    }
    for name, kwargs in cases.items():
        base = tmp_path / name.replace(" ", "_").replace("\0", "")
        proc, conf, log = _run_rollback(base, **kwargs)
        assert proc.returncode != 0, f"{name}: откат должен отказаться"
        if "файла нет" not in name and "симлинк" not in name:
            assert conf.exists(), f"{name}: файл не тронут"
        assert log == [], f"{name}: systemctl не звался"


def test_apply_modes_survive_umask_077(tmp_path):
    root = world(tmp_path)
    old = os.umask(0o077)
    try:
        proc = run(root, ("--apply",))
    finally:
        os.umask(old)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (dropin(root).parent.stat().st_mode & 0o777) == 0o755  # не 0700
    assert (dropin(root).stat().st_mode & 0o777) == 0o644         # не 0600
    assert dropin(root).read_text() == CONF


def test_root_run_ignores_env_overrides(tmp_path):
    # подменный id=0: HW_TARGET_ROOT/HW_SYSTEMCTL игнорируются, видны настоящие пути
    root = world(tmp_path)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    (fakebin / "id").write_text("#!/usr/bin/env bash\necho 0\n")
    (fakebin / "id").chmod(0o755)
    proc = run(root, path_prefix=str(fakebin))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "/etc/systemd/system/" in proc.stdout
    assert str(root) not in proc.stdout
    assert str(root / "fake-systemctl") not in proc.stdout
