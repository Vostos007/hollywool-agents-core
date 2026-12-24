"""Карта ссылок bootstrap.sh покрывает каждую ссылку контура; исполняющая копия обновляется одной командой."""
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

from test_bootstrap import make_checkout, run_bootstrap

REPO = Path(__file__).resolve().parents[2]
BOOTSTRAP = REPO / "install" / "bootstrap.sh"
UPDATE = REPO / "install" / "update_exec_copy.sh"

# Ссылки, которыми контур пользуется на машине. Раньше часть ставилась руками, из-за чего
# указывала на разные деревья (BL-6a556729). lane/lane_scope/worker_lane_contract сняты в #450.
# deny-dangerous.sh добавляется отдельным PR.
CONTOUR_LINKS = {
    "bin/hw-secrets": "$HOME/.local/bin/hw-secrets",
    "bin/hw-update": "$HOME/.local/bin/hw-update",
    "bin/hw-home": "$HOME/.local/bin/hw-home",
    "bin/hw-ops": "$HOME/.local/bin/hw-ops",
    "bin/hw-permit": "$HOME/.local/bin/hw-permit",
    "bin/gh-ledger": "$HOME/.local/bin/gh-ledger",
    "tools/claude-plugins": "$HOME/.agents/claude-plugins",
    "tools/shims/infisical-hw-run": "$HOME/.local/bin/infisical-hw-run",
    "hooks/no_hidden_agents.py": "$HOME/.agents/hooks/no_hidden_agents.py",
    "orchestration/jev/pi_jev.ts": "$HOME/.pi/agent/extensions/hollywool-jev.ts",
    "orchestration/jev/opencode_jev.ts": "$HOME/.config/opencode/plugin/hollywool-jev.ts",
    "orchestration/jev/hermes_jev": "$HOME/.hermes/plugins/hollywool-jev",
}


def bootstrap_map() -> dict:
    text = BOOTSTRAP.read_text(encoding="utf-8")
    body = text[text.index("MAP=(") : text.index("\n)\n", text.index("MAP=("))]
    return dict(re.findall(r'^\s*"([^":]+):([^"]+)"\s*$', body, re.M))


def test_map_covers_every_contour_link():
    mapped = bootstrap_map()
    missing = {src: dst for src, dst in CONTOUR_LINKS.items() if mapped.get(src) != dst}
    assert not missing, f"в карте bootstrap.sh нет ссылок контура: {missing}"


def test_map_sources_exist_and_targets_are_unique():
    mapped = bootstrap_map()
    absent = [src for src in mapped if src != "." and not (REPO / src).exists()]
    assert not absent, f"в репозитории нет источников карты: {absent}"
    assert len(set(mapped.values())) == len(mapped), "две записи карты ведут в одну цель"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def make_origin_and_exec_copy(tmp: Path, upstream_adds_ignored_file: bool = False):
    origin = tmp / "origin.git"
    seed = tmp / "seed"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    git(seed, "config", "user.email", "t@t")
    git(seed, "config", "user.name", "t")
    (seed / "f.txt").write_text("one\n")
    (seed / ".gitignore").write_text("secret.txt\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-qm", "one")
    git(seed, "push", "-q", "origin", "HEAD:main")
    copy = tmp / "exec-copy"
    subprocess.run(["git", "clone", "-q", str(origin), str(copy)], check=True, capture_output=True)
    git(copy, "checkout", "-q", "--detach", "origin/main")
    (seed / "f.txt").write_text("two\n")
    if upstream_adds_ignored_file:
        (seed / "secret.txt").write_text("upstream version\n")
        git(seed, "add", "-f", "secret.txt")
    git(seed, "commit", "-qam", "two")
    git(seed, "push", "-q", "origin", "HEAD:main")
    return copy, git(seed, "rev-parse", "HEAD")


def run_update(copy: Path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["/bin/bash", str(UPDATE), str(copy)], capture_output=True, text=True, env=env)


def test_update_moves_clean_copy_to_origin_main_detached(tmp_path):
    copy, new_head = make_origin_and_exec_copy(tmp_path)
    result = run_update(copy)
    assert result.returncode == 0, result.stderr
    assert git(copy, "rev-parse", "HEAD") == new_head
    assert git(copy, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"  # detached


def test_update_refuses_dirty_copy_and_changes_nothing(tmp_path):
    copy, _ = make_origin_and_exec_copy(tmp_path)
    before = git(copy, "rev-parse", "HEAD")
    (copy / "f.txt").write_text("local edit\n")
    result = run_update(copy)
    assert result.returncode == 3
    assert "грязн" in result.stderr
    assert git(copy, "rev-parse", "HEAD") == before
    assert (copy / "f.txt").read_text() == "local edit\n"


def test_update_refuses_a_path_that_is_not_a_git_copy(tmp_path):
    result = run_update(tmp_path)
    assert result.returncode == 2
    assert "не git-копия" in result.stderr


def test_update_refuses_nested_dir_inside_foreign_repo(tmp_path):
    """Каталог внутри чужого work tree — не исполняющая копия (show-toplevel != путь)."""
    copy, _ = make_origin_and_exec_copy(tmp_path)
    nested = copy / "nested-not-a-copy"
    nested.mkdir()
    before = git(copy, "rev-parse", "HEAD")
    before_ref = git(copy, "rev-parse", "--abbrev-ref", "HEAD")
    result = run_update(nested)
    assert result.returncode == 2, result.stderr
    assert "не git-копия" in result.stderr
    assert git(copy, "rev-parse", "HEAD") == before
    assert git(copy, "rev-parse", "--abbrev-ref", "HEAD") == before_ref


def test_update_refuses_to_overwrite_ignored_local_file_that_becomes_tracked(tmp_path):
    copy, _ = make_origin_and_exec_copy(tmp_path, upstream_adds_ignored_file=True)
    (copy / "secret.txt").write_text("my local secret\n")
    before = git(copy, "rev-parse", "HEAD")
    result = run_update(copy)
    assert result.returncode == 4
    assert (copy / "secret.txt").read_text() == "my local secret\n"
    assert git(copy, "rev-parse", "HEAD") == before


def test_update_refuses_detached_head_with_unpublished_local_commits(tmp_path):
    copy, _ = make_origin_and_exec_copy(tmp_path)
    git(copy, "config", "user.email", "t@t")
    git(copy, "config", "user.name", "t")
    (copy / "local.txt").write_text("only here\n")
    git(copy, "add", "-A")
    git(copy, "commit", "-qm", "local only")
    local = git(copy, "rev-parse", "HEAD")
    result = run_update(copy)
    assert result.returncode == 3
    assert "коммиты, которых нет в origin/main" in result.stderr
    assert git(copy, "rev-parse", "HEAD") == local


# --- bootstrap: раскладки и атомарность -----------------------------------------------------

HOOK = "no_hidden_agents.py"


def test_install_into_standard_agents_home_is_noop_for_source_equal_target(tmp_path):
    home = tmp_path / "home"
    root = home / ".agents"
    make_checkout(root)
    (root / "hooks" / HOOK).write_text("# tracked source\n")
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    result = run_bootstrap(root, home)
    assert result.returncode == 0, result.stderr
    assert "REFUSE" not in result.stderr
    target = root / "hooks" / HOOK
    assert target.is_file() and not target.is_symlink()
    assert target.read_text() == "# tracked source\n"


def test_install_from_separate_tree_links_hook_into_agents_hooks(tmp_path):
    home = tmp_path / "home"
    root = tmp_path / "main-tools"
    make_checkout(root)
    (root / "hooks" / HOOK).write_text("# tracked source\n")
    (home / ".agents" / "hooks").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    result = run_bootstrap(root, home)
    assert result.returncode == 0, result.stderr
    assert os.readlink(home / ".agents" / "hooks" / HOOK) == str(root / "hooks" / HOOK)


def _shim(tmp_path: Path, name: str, body: str) -> dict:
    real = shutil.which(name)
    shim_dir = tmp_path / f"shim-{name}"
    shim_dir.mkdir()
    shim = shim_dir / name
    shim.write_text(f"#!/bin/bash\n{body.replace('REAL', real)}\n")
    shim.chmod(0o755)
    return {"PATH": f"{shim_dir}:{os.environ['PATH']}"}


def _repoint_setup(tmp_path: Path):
    home = tmp_path / "home"
    root = tmp_path / "main-tools"
    old_tree = tmp_path / "old-tree"
    make_checkout(root)
    (root / "hooks" / HOOK).write_text("# new\n")
    (old_tree / "hooks").mkdir(parents=True)
    (old_tree / "hooks" / HOOK).write_text("# old\n")
    link = home / ".agents" / "hooks" / HOOK
    link.parent.mkdir(parents=True)
    link.symlink_to(old_tree / "hooks" / HOOK)
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    return home, root, link, old_tree / "hooks" / HOOK


def test_repoint_failure_in_rename_keeps_the_old_guard_link(tmp_path):
    home, root, link, old_target = _repoint_setup(tmp_path)
    env = _shim(tmp_path, "python3", 'case "$*" in *os.replace*) exit 1;; esac\nexec REAL "$@"')
    result = run_bootstrap(root, home, ADOPT_LINKS="1", **env)
    assert result.returncode != 0
    assert link.is_symlink() and os.readlink(link) == str(old_target)


def test_repoint_never_deletes_the_link_first(tmp_path):
    home, root, link, old_target = _repoint_setup(tmp_path)
    # ln -sfn убирает цель и потом может упасть: окно без ссылки. Подмена воспроизводит это окно.
    env = _shim(tmp_path, "ln", 'case "$1" in -sfn) rm -f "${@: -1}"; exit 1;; esac\nexec REAL "$@"')
    run_bootstrap(root, home, ADOPT_LINKS="1", **env)
    assert link.is_symlink(), "сторож остался без ссылки"
    assert os.readlink(link) in (str(old_target), str(root / "hooks" / HOOK))


def test_sigterm_between_temp_link_and_replace_leaves_no_temp_and_old_guard(tmp_path):
    home, root, link, old_target = _repoint_setup(tmp_path)
    ready = tmp_path / "window-open"
    env = {k: v for k, v in os.environ.items() if k != "CODEX_HOME"}
    env.update(
        AGENTS_HOME=str(root), HOME=str(home), ADOPT_LINKS="1",
        BOOTSTRAP_TEST_HOLD=str(ready), BOOTSTRAP_ALLOW_TEST_HOLD="1",
        TMPDIR=str(tmp_path),  # окно открывается только внутри TMPDIR, а --basetemp бывает вне его (#652)
    )
    proc = subprocess.Popen(
        ["/bin/bash", str(BOOTSTRAP), "--root", str(root), "--home", str(home)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 20
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists(), "окно между созданием ссылки и заменой не открылось"
        assert list(link.parent.glob(HOOK + ".bootstrap-new.*")), "временной ссылки в окне нет"
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=20)
        # bash на SIGTERM умирает сразу, а временную ссылку убирает его дочерний python3 (#745):
        # assert честен только после смерти всей группы, поэтому ждём её окончания.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.005)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    assert list(link.parent.glob(HOOK + ".bootstrap-new.*")) == [], "временная ссылка осталась"
    assert link.is_symlink() and os.readlink(link) == str(old_target)


def test_bootstrap_removes_stale_temp_links_of_its_own_pattern(tmp_path):
    home, root, link, _ = _repoint_setup(tmp_path)
    stale = link.parent / (HOOK + ".bootstrap-new.99999")
    stale.symlink_to("/nonexistent")
    foreign = link.parent / (HOOK + ".bootstrap-new.keep")
    foreign.write_text("not a link\n")
    result = run_bootstrap(root, home, ADOPT_LINKS="1")
    assert result.returncode == 0, result.stderr
    assert not stale.is_symlink()
    assert foreign.read_text() == "not a link\n"


def test_default_checkout_with_agents_home_unset_skips_hook_link(tmp_path):
    # BOOTSTRAP: AGENTS_HOME не задан, чекаут лежит в умолчательном ~/.agents — цель хука
    # и есть файл-источник (замечание ревью GitHub к #441; worker_lane_contract снят в #450).
    home = tmp_path / "home"
    root = home / ".agents"
    make_checkout(root)
    (root / "hooks" / HOOK).write_text("# tracked source\n")
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in ("CODEX_HOME", "AGENTS_HOME")}
    env["HOME"] = str(home)
    assert "AGENTS_HOME" not in env
    result = subprocess.run(
        ["/bin/bash", str(BOOTSTRAP), "--root", str(root), "--home", str(home)],
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "REFUSE" not in result.stderr
    target = root / "hooks" / HOOK
    assert target.is_file() and not target.is_symlink()
