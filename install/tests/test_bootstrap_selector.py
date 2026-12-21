"""BOOTSTRAP_ONLY выбирает записи карты, BOOTSTRAP_LINKS_ONLY=1 оставляет только ссылки."""
import os
import shutil
import subprocess
from pathlib import Path

from test_bootstrap import make_checkout, run_bootstrap

REPO = Path(__file__).resolve().parents[2]
HOOK = "no_hidden_agents.py"
HOOK_SRC = f"hooks/{HOOK}"


def setup(tmp_path: Path):
    home = tmp_path / "home"
    root = tmp_path / "main-tools"
    old = tmp_path / "old-tree"
    make_checkout(root)
    (root / "bin").mkdir(exist_ok=True)  # make_checkout после main уже создаёт bin/
    (root / "hooks" / HOOK).write_text("# new hook\n")
    (root / "bin" / "hw-ops").write_text("# new ops\n")
    (old / "hooks").mkdir(parents=True)
    (old / "bin").mkdir()
    (old / "hooks" / HOOK).write_text("# old hook\n")
    (old / "bin" / "hw-ops").write_text("# old ops\n")
    hook_link = home / ".agents" / "hooks" / HOOK
    ops_link = home / ".local" / "bin" / "hw-ops"
    for link, target in ((hook_link, old / "hooks" / HOOK), (ops_link, old / "bin" / "hw-ops")):
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    return home, root, hook_link, ops_link, old


def python_calls_shim(tmp_path: Path):
    """python3 в PATH записывает свои аргументы: так видно, что install/* не запускался."""
    real = shutil.which("python3")
    shim_dir = tmp_path / "shim-python3"
    shim_dir.mkdir()
    log = tmp_path / "python-calls.log"
    shim = shim_dir / "python3"
    shim.write_text(f'#!/bin/bash\necho "$*" >> "{log}"\nexec {real} "$@"\n')
    shim.chmod(0o755)
    return {"PATH": f"{shim_dir}:{os.environ['PATH']}"}, log


def test_only_repoints_selected_entry_and_leaves_others(tmp_path):
    home, root, hook_link, ops_link, old = setup(tmp_path)
    env, log = python_calls_shim(tmp_path)
    result = run_bootstrap(
        root, home, ADOPT_LINKS="1", BOOTSTRAP_ONLY=HOOK_SRC, BOOTSTRAP_LINKS_ONLY="1", **env
    )
    assert result.returncode == 0, result.stderr
    assert os.readlink(hook_link) == str(root / "hooks" / HOOK)
    assert os.readlink(ops_link) == str(old / "bin" / "hw-ops"), "запись вне списка тронута"
    calls = log.read_text() if log.exists() else ""
    assert "/install/" not in calls, f"режим только ссылок запустил install/*: {calls}"


def test_links_only_without_only_skips_sync_check_and_hooks(tmp_path):
    home, root, hook_link, ops_link, _ = setup(tmp_path)
    env, log = python_calls_shim(tmp_path)
    result = run_bootstrap(root, home, ADOPT_LINKS="1", BOOTSTRAP_LINKS_ONLY="1", **env)
    assert result.returncode == 0, result.stderr
    assert os.readlink(hook_link) == str(root / "hooks" / HOOK)
    assert os.readlink(ops_link) == str(root / "bin" / "hw-ops")
    assert "/install/" not in (log.read_text() if log.exists() else "")
    assert "install/sync" not in result.stdout
    assert not (root / ".contour-state.json").exists()
    assert not list(root.glob(".bootstrap-transaction.*"))


def test_unknown_name_in_only_refuses_before_any_change(tmp_path):
    home, root, hook_link, ops_link, old = setup(tmp_path)
    result = run_bootstrap(
        root, home, ADOPT_LINKS="1", BOOTSTRAP_ONLY=f"{HOOK_SRC},no/such/entry",
        BOOTSTRAP_LINKS_ONLY="1",
    )
    assert result.returncode == 1
    assert "no/such/entry" in result.stderr
    assert os.readlink(hook_link) == str(old / "hooks" / HOOK)
    assert os.readlink(ops_link) == str(old / "bin" / "hw-ops")


def test_only_with_failing_replace_keeps_old_target_and_touches_nothing_else(tmp_path):
    home, root, hook_link, ops_link, old = setup(tmp_path)
    real = shutil.which("python3")
    shim_dir = tmp_path / "shim-fail"
    shim_dir.mkdir()
    shim = shim_dir / "python3"
    shim.write_text(f'#!/bin/bash\ncase "$*" in *os.replace*) exit 1;; esac\nexec {real} "$@"\n')
    shim.chmod(0o755)
    result = run_bootstrap(
        root, home, ADOPT_LINKS="1", BOOTSTRAP_ONLY=HOOK_SRC, BOOTSTRAP_LINKS_ONLY="1",
        PATH=f"{shim_dir}:{os.environ['PATH']}",
    )
    assert result.returncode != 0
    assert os.readlink(hook_link) == str(old / "hooks" / HOOK)
    assert os.readlink(ops_link) == str(old / "bin" / "hw-ops")


def test_adopt_links_applies_only_to_selected_entries(tmp_path):
    home, root, hook_link, ops_link, old = setup(tmp_path)
    # без выбора чужая ссылка hw-ops отказала бы; с выбором hook она вне проверки
    result = run_bootstrap(
        root, home, BOOTSTRAP_ONLY=HOOK_SRC, BOOTSTRAP_LINKS_ONLY="1",
        ADOPT_LINKS="1",
    )
    assert result.returncode == 0, result.stderr
    assert os.readlink(ops_link) == str(old / "bin" / "hw-ops")


def test_repoint_log_is_ignored_by_git():
    out = subprocess.run(
        ["git", "check-ignore", "-q", ".bootstrap-repoint.log"], cwd=REPO, check=False
    )
    assert out.returncode == 0, ".bootstrap-repoint.log не в .gitignore"


import pytest  # noqa: E402


@pytest.mark.parametrize("pattern", ["hook?", "hook*", "*", "[h]ooks", "{hooks}"])
def test_glob_characters_in_only_are_literal_names_and_refuse(tmp_path, pattern):
    home, root, hook_link, ops_link, old = setup(tmp_path)
    # cwd = корень чекаута: там есть каталог hooks, под который подошёл бы шаблон
    env = {k: v for k, v in os.environ.items() if k != "CODEX_HOME"}
    env.update(
        AGENTS_HOME=str(root), HOME=str(home), ADOPT_LINKS="1",
        BOOTSTRAP_ONLY=pattern, BOOTSTRAP_LINKS_ONLY="1",
    )
    result = subprocess.run(
        ["/bin/bash", str(REPO / "install" / "bootstrap.sh"), "--root", str(root), "--home", str(home)],
        capture_output=True, text=True, env=env, cwd=root,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert pattern in result.stderr
    assert not (home / ".claude" / "hooks").exists(), "шаблон раскрылся в имя файла и привязал каталог"
    assert os.readlink(hook_link) == str(old / "hooks" / HOOK)
    assert os.readlink(ops_link) == str(old / "bin" / "hw-ops")


def run_selector(tmp_path, value):
    """Запуск с BOOTSTRAP_ONLY=value (в том числе пустым) и ADOPT_LINKS=1 из корня чекаута."""
    home, root, hook_link, ops_link, old = setup(tmp_path)
    env = {k: v for k, v in os.environ.items() if k not in ("CODEX_HOME", "BOOTSTRAP_ONLY")}
    env.update(
        AGENTS_HOME=str(root), HOME=str(home), ADOPT_LINKS="1", BOOTSTRAP_LINKS_ONLY="1",
        BOOTSTRAP_ONLY=value,
    )
    result = subprocess.run(
        ["/bin/bash", str(REPO / "install" / "bootstrap.sh"), "--root", str(root), "--home", str(home)],
        capture_output=True, text=True, env=env, cwd=root,
    )
    return result, hook_link, ops_link, old, root, home


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        f"\n{HOOK_SRC}",
        f"{HOOK_SRC}\nbin/unknown",
        f"{HOOK_SRC}\tbin/hw-ops",
        f"{HOOK_SRC}\rbin/hw-ops",
        f"{HOOK_SRC},,bin/hw-ops",
        ",",
    ],
)
def test_malformed_or_empty_only_fails_closed_and_changes_nothing(tmp_path, value):
    result, hook_link, ops_link, old, _, _ = run_selector(tmp_path, value)
    assert result.returncode == 1, f"{value!r}: {result.stdout}{result.stderr}"
    assert "BOOTSTRAP_ONLY" in result.stderr
    assert os.readlink(hook_link) == str(old / "hooks" / HOOK), "пустой выбор принят за «всё»"
    assert os.readlink(ops_link) == str(old / "bin" / "hw-ops")


def test_trailing_comma_is_one_name_and_works(tmp_path):
    result, hook_link, ops_link, old, root, _ = run_selector(tmp_path, f"{HOOK_SRC},")
    assert result.returncode == 0, result.stderr
    assert os.readlink(hook_link) == str(root / "hooks" / HOOK)
    assert os.readlink(ops_link) == str(old / "bin" / "hw-ops")


def test_unset_only_still_means_everything(tmp_path):
    home, root, hook_link, ops_link, _ = setup(tmp_path)
    env = {k: v for k, v in os.environ.items() if k not in ("CODEX_HOME", "BOOTSTRAP_ONLY")}
    env.update(AGENTS_HOME=str(root), HOME=str(home), ADOPT_LINKS="1", BOOTSTRAP_LINKS_ONLY="1")
    result = subprocess.run(
        ["/bin/bash", str(REPO / "install" / "bootstrap.sh"), "--root", str(root), "--home", str(home)],
        capture_output=True, text=True, env=env, cwd=root,
    )
    assert result.returncode == 0, result.stderr
    assert os.readlink(ops_link) == str(root / "bin" / "hw-ops")


def test_only_missing_source_fails_with_entry_name(tmp_path):
    """Явно запрошенная запись без источника — отказ, не SKIP с rc=0."""
    home, root, hook_link, ops_link, old = setup(tmp_path)
    missing = "bin/gh-ledger"
    assert not (root / missing).exists()
    result = run_bootstrap(
        root, home, ADOPT_LINKS="1", BOOTSTRAP_ONLY=missing, BOOTSTRAP_LINKS_ONLY="1",
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert missing in result.stderr or str(root / missing) in result.stderr
    assert os.readlink(hook_link) == str(old / "hooks" / HOOK)
    assert os.readlink(ops_link) == str(old / "bin" / "hw-ops")


def test_repoint_log_failure_rolls_back_earlier_links(tmp_path):
    """Ошибка записи журнала после начала замены — откат уже созданных ссылок."""
    home, root, hook_link, ops_link, old = setup(tmp_path)
    update_link = home / ".local" / "bin" / "hw-update"
    # bin/hw-update нужна новая LINK (в MAP раньше hw-ops); hw-ops — REPOINT (журнал в AGENTS_HOME)
    root.chmod(0o555)
    try:
        result = run_bootstrap(
            root, home, ADOPT_LINKS="1",
            BOOTSTRAP_ONLY="bin/hw-update,bin/hw-ops", BOOTSTRAP_LINKS_ONLY="1",
        )
    finally:
        root.chmod(0o755)
    assert result.returncode != 0, result.stdout + result.stderr
    assert not update_link.exists(), "LINK не откачен после сбоя журнала"
    assert os.readlink(hook_link) == str(old / "hooks" / HOOK)  # вне выбора - не тронута
    assert os.readlink(ops_link) == str(old / "bin" / "hw-ops")


def test_hard_link_is_not_already_ready(tmp_path):
    """Жёсткая ссылка ≠ «уже готово»: только symlink с readlink == источник."""
    home = tmp_path / "home"
    root = tmp_path / "main-tools"
    make_checkout(root)
    src = root / "bin" / "hw-ops"
    src.write_text("#!/bin/sh\n# v1\n")
    dst = home / ".local" / "bin" / "hw-ops"
    dst.parent.mkdir(parents=True)
    os.link(src, dst)
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    result = run_bootstrap(
        root, home, BOOTSTRAP_ONLY="bin/hw-ops", BOOTSTRAP_LINKS_ONLY="1",
    )
    assert result.returncode != 0 or (dst.is_symlink() and os.readlink(dst) == str(src))
    if not dst.is_symlink():
        assert "REFUSE" in result.stderr or result.returncode != 0
    # имитация checkout: новый inode у источника, жёсткая ссылка устарела
    src.unlink()
    src.write_text("#!/bin/sh\n# v2\n")
    if dst.exists() and not dst.is_symlink():
        assert dst.read_text() != src.read_text()


def test_already_ready_when_home_is_symlink_and_path_spellings_differ(tmp_path):
    """HOME — symlink; цель указывает на источник другим написанием → OK (уже), rc=0."""
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    home = tmp_path / "home_link"
    home.symlink_to(real_home)
    # чекаут в ~/.agents (как hw-update): AGENTS_HOME — реальное написание
    root = real_home / ".agents"
    make_checkout(root)
    src = root / "bin" / "hw-ops"
    src.write_text("# ops\n")
    # существующая ссылка записана через другое написание того же источника
    src_via_home_link = home / ".agents" / "bin" / "hw-ops"
    dst = real_home / ".local" / "bin" / "hw-ops"
    dst.parent.mkdir(parents=True)
    dst.symlink_to(src_via_home_link)
    (real_home / ".claude").mkdir(parents=True, exist_ok=True)
    assert os.readlink(dst) != str(src)
    assert os.path.realpath(os.readlink(dst)) == os.path.realpath(src)
    result = run_bootstrap(
        root, home, BOOTSTRAP_ONLY="bin/hw-ops", BOOTSTRAP_LINKS_ONLY="1",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK (уже)" in result.stdout
    assert dst.is_symlink()
    assert os.path.realpath(dst) == os.path.realpath(src)


def _full_map_checkout(root: Path):
    """Чекаут со всей картой bootstrap."""
    make_checkout(root)
    (root / "hooks" / HOOK).write_text("# new hook\n")
    for name in ("hw-ops", "hw-permit", "hw-secrets", "gh-ledger", "horcachat"):
        (root / "bin" / name).write_text("#!/bin/sh\n")
    (root / "tools" / "claude-plugins").mkdir(parents=True)
    (root / "tools" / "agy-plugins").mkdir(parents=True)
    (root / "tools" / "codex-plugins").mkdir(parents=True)
    (root / "tools" / "shims").mkdir(parents=True)
    (root / "tools" / "shims" / "infisical-hw-run").write_text("#!/bin/sh\n")
    jev = root / "orchestration" / "jev"
    jev.mkdir(parents=True)
    for name in ("pi_jev.ts", "opencode_jev.ts", "hermes_jev"):
        (jev / name).write_text("// jev\n")


def test_full_map_survives_home_symlink_and_realpath_agents_home(tmp_path):
    """Bootstrap recognizes the same targets on repeat when HOME is a symlink."""
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    home = tmp_path / "home_link"
    home.symlink_to(real_home)
    root = real_home / ".agents"
    _full_map_checkout(root)
    env = {k: v for k, v in os.environ.items() if k != "CODEX_HOME"}
    env.update(AGENTS_HOME=str(root), HOME=str(home), BOOTSTRAP_LINKS_ONLY="1")
    run = lambda: subprocess.run(
        ["/bin/bash", str(REPO / "install" / "bootstrap.sh")],
        capture_output=True, text=True, env=env, cwd=root,
    )
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert "REFUSE" not in first.stdout + first.stderr
    again = run()
    assert again.returncode == 0, again.stdout + again.stderr
    out = again.stdout + again.stderr
    assert "REFUSE" not in out
    assert out.count("OK (уже)") == first.stdout.count("LINK:") + first.stdout.count("OK (уже)"), out
    assert "LINK:" not in out
    assert (home / ".local/bin/horcachat").resolve() == root / "bin/horcachat"


def test_dangling_relative_link_from_checkout_is_not_already_ready(tmp_path):
    """Ревью к prev-rev (2): висячая ссылка с относительной целью, запуск из
    чекаута (cwd=репо, как realpath -m и разворачивает) — не «OK (уже)»:
    ADOPT_LINKS=0 → REFUSE, ADOPT_LINKS=1 → REPOINT (как на prev-rev)."""
    home, root, _hook_link, ops_link, _old = setup(tmp_path)
    ops_link.unlink()
    ops_link.symlink_to("bin/hw-ops")  # относительная цель: ~/.local/bin/bin/hw-ops не существует
    env = {k: v for k, v in os.environ.items() if k != "CODEX_HOME"}
    env.update(AGENTS_HOME=str(root), HOME=str(home), BOOTSTRAP_ONLY="bin/hw-ops", BOOTSTRAP_LINKS_ONLY="1")
    argv = ["/bin/bash", str(REPO / "install" / "bootstrap.sh")]
    refuse = subprocess.run(argv, capture_output=True, text=True, env=env, cwd=root)
    assert refuse.returncode == 1, refuse.stdout + refuse.stderr
    assert "REFUSE" in refuse.stderr
    assert ops_link.is_symlink() and os.readlink(ops_link) == "bin/hw-ops", "цель тронута без ADOPT_LINKS"
    adopt = subprocess.run(
        argv, capture_output=True, text=True, env={**env, "ADOPT_LINKS": "1"}, cwd=root,
    )
    assert adopt.returncode == 0, adopt.stdout + adopt.stderr
    assert "REPOINT" in adopt.stdout
    assert os.readlink(ops_link) == str(root / "bin" / "hw-ops")


def test_test_hold_outside_tmpdir_writes_nothing(tmp_path):
    """BOOTSTRAP_TEST_HOLD вне TMPDIR / без разрешения — боевой код ничего туда не пишет."""
    home, root, hook_link, ops_link, old = setup(tmp_path)
    hold = home / "outside-hold-flag"
    assert not hold.exists()
    result = run_bootstrap(
        root, home, ADOPT_LINKS="1", BOOTSTRAP_ONLY=HOOK_SRC, BOOTSTRAP_LINKS_ONLY="1",
        BOOTSTRAP_TEST_HOLD=str(hold),
    )
    assert not hold.exists(), "тестовый шов записал файл вне назначения"
    # без ALLOW ссылки всё же применяются (шов игнорируется)
    assert result.returncode == 0, result.stderr
    assert os.readlink(hook_link) == str(root / "hooks" / HOOK)
