"""Тесты узкого sudo-входа hw-root-apply: без root и без сети.

Программа читает константы путей из блока BEGIN/END HW PATHS; тест делает копию
с путями во временном каталоге и подменяет git тестовой переменной
HW_ROOT_APPLY_TEST_GIT. EUID-проверка подменяется переменными
HW_ROOT_APPLY_TEST_EUID / HW_ROOT_APPLY_TEST_SUDO_USER. Программа не вызывает
внешний id: EUID — builtin bash, поэтому подменять двоичный id не нужно.
Все подменные переменные действуют ТОЛЬКО пока копия лежит вне /usr/local/sbin —
гейт G5 проверяет это отдельной копией с переносом guard-каталога.
"""

import fcntl
import hashlib
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "ops" / "hw-root-apply" / "hw-root-apply"
INSTALL = ROOT / "ops" / "hw-root-apply" / "install.sh"
SELF_UPDATE = ROOT / "root-scripts" / "hw-root-apply-self-update.sh"

BEGIN = "# BEGIN HW PATHS"
END = "# END HW PATHS"
GUARD_LINE = 'HW_GUARD_PREFIX="/usr/local/sbin"'

FAKE_GIT = """#!/usr/bin/env bash
set -u
mode="${HW_FAKE_GIT_MODE:-ok}"
head="${HW_FAKE_GIT_HEAD:-0000000000000000000000000000000000000000}"
origin="${HW_FAKE_GIT_ORIGIN:-$head}"
if [ "$mode" = "mismatch" ]; then origin="${head}b"; fi
sub=""
skip=0
for a in "$@"; do
  if [ "$skip" = 1 ]; then skip=0; continue; fi
  if [ "$a" = "-C" ]; then skip=1; continue; fi
  if [ -z "$sub" ]; then sub="$a"; fi
done
case "$sub" in
  fetch)
    if [ "$mode" = "fetch-fail" ]; then echo "fake git: fetch failed" >&2; exit 1; fi
    ;;
  reset)
    ;;
  rev-parse)
    case "$*" in
      *"origin/main"*) echo "$origin" ;;
      *) echo "$head" ;;
    esac
    ;;
  status)
    if [ "$mode" = "status-fail" ]; then echo "fake git: status failed" >&2; exit 1; fi
    if [ "$mode" = "dirty" ]; then echo " M tracked.txt"; fi
    ;;
esac
"""


def rewrite_paths(source: str, lines: list[str]) -> str:
    start = source.index(BEGIN)
    end = source.index(END)
    return source[:start] + BEGIN + "\n" + "\n".join(lines) + "\n\n" + source[end:]


class World:
    """Временный мир: root-каталог, клон, журнал, вывод, фейковый git."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "hw-root"
        self.repo = self.root / "repo"
        self.scripts = self.repo / "root-scripts"
        self.scripts.mkdir(parents=True)
        self.log = tmp_path / "journal.log"
        self.outdir = tmp_path / "run-outputs"
        self.fakebin = tmp_path / "fakebin"
        self.fakebin.mkdir()
        self.fake_git = self.fakebin / "fake-git"
        self.fake_git.write_text(FAKE_GIT)
        self.fake_git.chmod(0o755)
        self.tmp_path = tmp_path

    def program(self, guard_dir: Path | None = None) -> Path:
        text = rewrite_paths(PROGRAM.read_text(), [
            f'HW_ROOT_DIR="{self.root}"',
            f'HW_LOCK_FILE="{self.root}/lock"',
            f'HW_REPO_DIR="{self.repo}"',
            f'HW_DEPLOY_KEY="{self.root}/deploy_key"',
            f'HW_KNOWN_HOSTS="{self.root}/known_hosts"',
            f'HW_LOG_FILE="{self.log}"',
            f'HW_OUT_DIR="{self.outdir}"',
            'HW_SCRIPTS_DIRNAME="root-scripts"',
        ])
        if guard_dir is not None:
            assert GUARD_LINE in text
            text = text.replace(GUARD_LINE, f'HW_GUARD_PREFIX="{guard_dir}"')
            prog = guard_dir
            prog.mkdir(parents=True, exist_ok=True)
        else:
            prog = self.tmp_path / "bin"
            prog.mkdir(exist_ok=True)
        target = prog / "hw-root-apply"
        target.write_text(text)
        target.chmod(0o755)
        return target

    def env(self, git_mode: str = "ok") -> dict[str, str]:
        return {
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": str(self.tmp_path),
            "HW_ROOT_APPLY_TEST_EUID": "0",
            "HW_ROOT_APPLY_TEST_SUDO_USER": "orca",
            "HW_ROOT_APPLY_TEST_GIT": str(self.fake_git),
            "HW_FAKE_GIT_MODE": git_mode,
            "HW_FAKE_GIT_HEAD": "a" * 40,
            "HW_FAKE_GIT_ORIGIN": "a" * 40,
        }

    def add_script(self, name: str, body: str, symlink: bool = False) -> Path:
        path = self.scripts / f"{name}.sh"
        path.write_text("#!/usr/bin/env bash\n" + body)
        path.chmod(0o755)
        if symlink:
            link = self.scripts / f"link-{name}.sh"
            link.symlink_to(path)
            return link
        return path

    def run(self, prog: Path, *args: str, git_mode: str = "ok") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(prog), *args],
            capture_output=True,
            text=True,
            env=self.env(git_mode=git_mode),
            check=False,
        )


def test_bad_names_are_rejected_with_code_2(tmp_path):
    world = World(tmp_path)
    prog = world.program()
    for bad in ("../x", "a;b", "", "UPPER"):
        result = world.run(prog, bad)
        assert result.returncode == 2, (bad, result.stdout, result.stderr)
        assert not world.log.exists(), bad


def test_extra_arg_and_force_are_rejected_with_code_2(tmp_path):
    world = World(tmp_path)
    prog = world.program()
    world.add_script("ok", "true")
    result = world.run(prog, "ok", "--apply", "extra")
    assert result.returncode == 2
    result = world.run(prog, "ok", "--force")
    assert result.returncode == 2


def test_missing_script_is_code_4(tmp_path):
    world = World(tmp_path)
    prog = world.program()
    result = world.run(prog, "missing")
    assert result.returncode == 4
    assert not world.log.exists()


def test_symlink_script_is_code_4(tmp_path):
    world = World(tmp_path)
    prog = world.program()
    world.add_script("ok", "true", symlink=True)
    result = world.run(prog, "link-ok")
    assert result.returncode == 4
    assert not world.log.exists()


def test_scripts_dir_symlink_is_code_4_and_bytes_never_run(tmp_path):
    """Симлинк на root-scripts уводит исполнение за пределы root-клона — отказ."""
    world = World(tmp_path)
    prog = world.program()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "escape.sh").write_text("#!/usr/bin/env bash\necho ORCA_BYTES_EXECUTED\n")
    world.scripts.rmdir()
    world.scripts.symlink_to(outside)
    result = world.run(prog, "escape")
    assert result.returncode == 4
    assert "ORCA_BYTES_EXECUTED" not in result.stdout
    assert not world.log.exists()


def test_repo_dir_symlink_is_code_4_and_bytes_never_run(tmp_path):
    """Симлинк на сам root-клон — тоже отказ: байты должны быть из repo."""
    import shutil

    world = World(tmp_path)
    prog = world.program()
    outside = tmp_path / "outside"
    esc = outside / "root-scripts"
    esc.mkdir(parents=True)
    (esc / "escape.sh").write_text("#!/usr/bin/env bash\necho ORCA_BYTES_EXECUTED\n")
    shutil.rmtree(world.repo)
    world.repo.symlink_to(outside)
    result = world.run(prog, "escape")
    assert result.returncode == 4
    assert "ORCA_BYTES_EXECUTED" not in result.stdout
    assert not world.log.exists()


def test_git_status_error_is_code_3_and_script_never_runs(tmp_path):
    """Ошибка самой команды git status — не «чисто», а отказ с кодом 3."""
    world = World(tmp_path)
    prog = world.program()
    marker = world.scripts / "marker"
    world.add_script("ok", f"touch {marker}")
    result = world.run(prog, "ok", git_mode="status-fail")
    assert result.returncode == 3
    assert not marker.exists()
    journal = world.log.read_text()
    assert " fail user=orca name=ok" in journal
    assert "rc=3" in journal
    assert " start " not in journal


def test_forbidden_pattern_script_is_code_5(tmp_path):
    world = World(tmp_path)
    prog = world.program()
    world.add_script("evil", "cat /etc/sudoers")
    result = world.run(prog, "evil")
    assert result.returncode == 5
    assert not world.log.exists()


def test_dry_run_passes_only_own_args_and_journals_start_end(tmp_path):
    world = World(tmp_path)
    prog = world.program()
    world.add_script("ok", 'printf \'args=%s\\n\' "$#"\n')
    result = world.run(prog, "ok")
    assert result.returncode == 0, result.stderr
    assert "args=0" in result.stdout
    journal = world.log.read_text()
    assert " start user=orca name=ok commit=" + "a" * 40 in journal
    assert " mode=dry" in journal
    assert " end user=orca name=ok " in journal
    assert " rc=0" in journal
    assert len(list(world.outdir.iterdir())) == 1


def test_apply_passes_exactly_apply_flag(tmp_path):
    world = World(tmp_path)
    prog = world.program()
    world.add_script("ok", 'printf \'args=%s:%s\\n\' "$#" "$1"\n')
    result = world.run(prog, "ok", "--apply")
    assert result.returncode == 0, result.stderr
    assert "args=1:--apply" in result.stdout
    assert " mode=apply" in world.log.read_text()


def test_fetch_error_is_code_3_and_script_never_runs(tmp_path):
    world = World(tmp_path)
    prog = world.program()
    marker = world.scripts / "marker"
    world.add_script("ok", f"touch {marker}")
    result = world.run(prog, "ok", git_mode="fetch-fail")
    assert result.returncode == 3
    assert not marker.exists()
    journal = world.log.read_text()
    assert " fail user=orca name=ok" in journal
    assert "rc=3" in journal
    assert " start " not in journal


def test_install_dry_run_writes_nothing(tmp_path):
    text = rewrite_paths(INSTALL.read_text(), [
        f'HW_SBIN_DIR="{tmp_path}/usr-local-sbin"',
        f'HW_SUDOERS_FILE="{tmp_path}/etc-sudoers.d/hw-root-apply"',
        f'HW_ROOT_DIR="{tmp_path}/var-lib-hw-root-apply"',
        f'HW_LOG_OUT_DIR="{tmp_path}/var-log-hw-root-apply.d"',
        'HW_REPO_URL="git@github.com:Vostos007/hollywool-agents.git"',
        'HW_SUDO_USER="orca"',
    ])
    installer = tmp_path / "install.sh"
    installer.write_text(text)
    installer.chmod(0o755)
    result = subprocess.run(
        [str(installer)],
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "план установки" in result.stdout
    assert "NOPASSWD" in result.stdout
    for absent in (
        tmp_path / "usr-local-sbin",
        tmp_path / "etc-sudoers.d",
        tmp_path / "var-lib-hw-root-apply",
        tmp_path / "var-log-hw-root-apply.d",
    ):
        assert not absent.exists()


def test_second_concurrent_run_is_code_6(tmp_path):
    world = World(tmp_path)
    prog = world.program()
    world.add_script("ok", "true")
    with open(world.root / "lock", "w") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = world.run(prog, "ok")
    assert result.returncode == 6
    assert not world.log.exists()


def test_dirty_or_mismatched_clone_is_code_3_and_script_never_runs(tmp_path):
    for mode in ("dirty", "mismatch"):
        world = World(tmp_path / mode)
        prog = world.program()
        marker = world.scripts / "marker"
        world.add_script("ok", f"touch {marker}")
        result = world.run(prog, "ok", git_mode=mode)
        assert result.returncode == 3, mode
        assert not marker.exists(), mode
        assert " start " not in world.log.read_text(), mode


def test_test_variables_are_ignored_inside_guard_dir(tmp_path):
    """Гейт G5: подменные переменные не действуют, если копия лежит в guard-каталоге.

    Программа-копия лежит в каталоге, который для неё объявлен guard-каталогом
    (имитация /usr/local/sbin). Подменные EUID/SUDO_USER должны игнорироваться:
    тогда срабатывает отказ по реальному EUID != 0 (код 1), а не проверка
    аргументов (код 2).
    """
    world = World(tmp_path)
    guard_dir = tmp_path / "guard-sbin-root"
    guard_dir.mkdir()
    prog = world.program(guard_dir=guard_dir)
    assert prog.parent == guard_dir
    env = world.env()
    env.pop("HW_ROOT_APPLY_TEST_GIT")
    result = subprocess.run(
        [str(prog)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 1, (result.returncode, result.stdout, result.stderr)
    assert "sudo" in result.stderr


def test_ssh_reads_only_own_config_and_own_key():
    """(а) ssh канала начинается с -F /dev/null: конфиг root не читается,
    предлагается только ключ канала из -i."""
    prog_line = next(
        line for line in PROGRAM.read_text().splitlines()
        if line.startswith("GIT_SSH_COMMAND=")
    )
    assert prog_line.startswith('GIT_SSH_COMMAND="ssh -F /dev/null -i ${HW_DEPLOY_KEY} '), prog_line
    assert "-o IdentitiesOnly=yes" in prog_line
    inst_line = next(
        line for line in INSTALL.read_text().splitlines()
        if line.startswith("git_ssh=")
    )
    assert inst_line.startswith('git_ssh="ssh -F /dev/null -i ${HW_ROOT_DIR}/deploy_key '), inst_line
    assert "-o IdentitiesOnly=yes" in inst_line


class SelfUpdateWorld:
    """Мир самообновления: имитация root-клона, установленной копии и бэкапа.

    Пути назначения переписываются (блок BEGIN/END HW PATHS); флаги владельца
    в install переписываются, потому что тест идёт без root и не может делать
    chown. Логика (bash -n, бэкап, install, сверка sha256) — боевые байты.
    """

    OLD = "#!/usr/bin/env bash\n# старая установленная версия\necho OLD\n"
    NEW = "#!/usr/bin/env bash\n# новая версия из root-клона\necho NEW\n"

    def __init__(self, tmp_path: Path):
        self.clone = tmp_path / "repo"
        self.scripts = self.clone / "root-scripts"
        self.scripts.mkdir(parents=True)
        self.ops_dir = self.clone / "ops" / "hw-root-apply"
        self.ops_dir.mkdir(parents=True)
        self.new_prog = self.ops_dir / "hw-root-apply"
        self.sbin = tmp_path / "sbin"
        self.sbin.mkdir()
        self.backup_dir = tmp_path / "var-lib-hw-root-apply"
        self.installed = self.sbin / "hw-root-apply"
        self.backup = self.backup_dir / "hw-root-apply.prev"
        self.script()

    def script(self) -> Path:
        text = rewrite_self_update_paths(SELF_UPDATE.read_text(), self.sbin, self.backup_dir)
        assert " -o root -g root " in text
        text = text.replace(" -o root -g root", "")
        path = self.scripts / "hw-root-apply-self-update.sh"
        path.write_text(text)
        path.chmod(0o755)
        return path

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.scripts / "hw-root-apply-self-update.sh"), *args],
            capture_output=True,
            text=True,
            env={"PATH": os.environ["PATH"]},
            check=False,
        )

    def stamp(self) -> tuple[int, int]:
        stat = self.installed.stat()
        return stat.st_ino, stat.st_mtime_ns


def rewrite_self_update_paths(text: str, sbin_dir: Path, backup_dir: Path) -> str:
    start = text.index(BEGIN)
    end = text.index(END)
    return (
        text[:start]
        + BEGIN + "\n"
        + f'HW_SBIN_DIR="{sbin_dir}"\n'
        + f'HW_BACKUP_DIR="{backup_dir}"\n'
        + END
        + text[end + len(END):]
    )


def test_self_update_dry_run_shows_both_hashes_and_changes_nothing(tmp_path):
    """(б) Сухой прогон показывает sha256 обеих версий и не пишет ничего."""
    w = SelfUpdateWorld(tmp_path)
    w.installed.write_text(w.OLD)
    w.new_prog.write_text(w.NEW)
    before = w.stamp()
    result = w.run()
    assert result.returncode == 0, result.stderr
    assert hashlib.sha256(w.OLD.encode()).hexdigest() in result.stdout
    assert hashlib.sha256(w.NEW.encode()).hexdigest() in result.stdout
    assert w.installed.read_text() == w.OLD
    assert w.stamp() == before
    assert not w.backup.exists()


def test_self_update_apply_installs_new_and_keeps_prev(tmp_path):
    """(б) --apply: старая в .prev, новая установлена, напечатана строка отката."""
    w = SelfUpdateWorld(tmp_path)
    w.installed.write_text(w.OLD)
    w.new_prog.write_text(w.NEW)
    result = w.run("--apply")
    assert result.returncode == 0, result.stderr
    assert w.installed.read_text() == w.NEW
    assert w.backup.read_text() == w.OLD
    assert f"Откат: install -m 0755 {w.backup} {w.installed}" in result.stdout


def test_self_update_rejects_broken_new_version(tmp_path):
    """(б) Новая версия не проходит bash -n — отказ, установленная не тронута."""
    w = SelfUpdateWorld(tmp_path)
    w.installed.write_text(w.OLD)
    w.new_prog.write_text("#!/usr/bin/env bash\nif true; then\n")
    before = w.stamp()
    result = w.run("--apply")
    assert result.returncode != 0, (result.returncode, result.stdout, result.stderr)
    assert w.installed.read_text() == w.OLD
    assert w.stamp() == before
    assert not w.backup.exists()


def test_self_update_same_version_is_rc0_without_writes(tmp_path):
    """(б) Одинаковые версии: «уже актуально», rc 0, ничего не пишется."""
    w = SelfUpdateWorld(tmp_path)
    w.installed.write_text(w.NEW)
    w.new_prog.write_text(w.NEW)
    before = w.stamp()
    result = w.run("--apply")
    assert result.returncode == 0, result.stderr
    assert "уже актуально" in result.stdout
    assert w.installed.read_text() == w.NEW
    assert w.stamp() == before
    assert not w.backup.exists()


def test_self_update_passes_program_deny_patterns_and_runs_dry(tmp_path):
    """(3) Настоящая программа не отклоняет самообновление запрет-шаблонами
    (код 5) и выполняет его всухую: путь к программе собирается из переменных,
    литерального пути в файле нет."""
    world = World(tmp_path)
    prog = world.program()
    src = world.repo / "ops" / "hw-root-apply" / "hw-root-apply"
    src.parent.mkdir(parents=True)
    src.write_text(SelfUpdateWorld.NEW)
    text = rewrite_self_update_paths(
        SELF_UPDATE.read_text(), tmp_path / "sbin", tmp_path / "var-lib"
    )
    script = world.scripts / "hw-root-apply-self-update.sh"
    script.write_text(text)
    script.chmod(0o755)
    result = world.run(prog, "hw-root-apply-self-update")
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert "сухой прогон" in result.stdout
    assert hashlib.sha256(SelfUpdateWorld.NEW.encode()).hexdigest() in result.stdout
