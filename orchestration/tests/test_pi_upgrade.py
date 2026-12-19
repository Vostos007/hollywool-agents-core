"""bin/pi-upgrade: версии ставятся рядом, ссылка переключается атомарно (08.10.2026:
`npm install -g` под живыми сессиями pi сломал ленивый импорт чанков)."""

import os
import stat
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "bin" / "pi-upgrade"


def _fake_npm(path: Path) -> Path:
    path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = view ]; then echo 2.0.0; exit 0; fi\n'
        '# install --prefix P --no-audit --no-fund PKG@VER\n'
        'prefix=$3; ver=${6##*@}\n'
        'mkdir -p "$prefix/node_modules/.bin"\n'
        'printf "%s" "$ver" > "$prefix/node_modules/.bin/pi"\n'
        'chmod +x "$prefix/node_modules/.bin/pi"\n'
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _run(tmp: Path, *args: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "PI_OPT_DIR": str(tmp / "opt"),
        "PI_BIN_LINK": str(tmp / "bin" / "pi"),
        "PI_NPM": str(_fake_npm(tmp / "npm")),
    }
    return subprocess.run([str(SCRIPT), *args], env=env, capture_output=True, text=True)


def test_upgrade_keeps_old_version_dir_and_switches_link(tmp_path: Path):
    (tmp_path / "bin").mkdir()
    assert _run(tmp_path, "1.1.0").returncode == 0
    old = (tmp_path / "opt" / "1.1.0" / "node_modules" / ".bin" / "pi")
    assert (tmp_path / "bin" / "pi").resolve() == old.resolve()
    done = _run(tmp_path)  # последняя версия — 2.0.0
    assert done.returncode == 0, done.stderr
    new = tmp_path / "opt" / "2.0.0" / "node_modules" / ".bin" / "pi"
    assert (tmp_path / "bin" / "pi").resolve() == new.resolve()
    assert old.read_text() == "1.1.0", "файлы старой версии под запущенными сессиями целы"
    assert not list((tmp_path / "opt").glob("*.tmp.*")), "временный каталог убран"


def test_failed_install_leaves_link_untouched(tmp_path: Path):
    (tmp_path / "bin").mkdir()
    assert _run(tmp_path, "1.1.0").returncode == 0
    link_before = os.readlink(tmp_path / "bin" / "pi")
    (tmp_path / "npm").write_text("#!/bin/sh\nexit 1\n")
    env = {**os.environ, "PI_OPT_DIR": str(tmp_path / "opt"),
           "PI_BIN_LINK": str(tmp_path / "bin" / "pi"), "PI_NPM": str(tmp_path / "npm")}
    bad = subprocess.run([str(SCRIPT), "3.0.0"], env=env, capture_output=True, text=True)
    assert bad.returncode != 0
    assert os.readlink(tmp_path / "bin" / "pi") == link_before
    assert not (tmp_path / "opt" / "3.0.0").exists()
