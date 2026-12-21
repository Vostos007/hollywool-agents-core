"""Wave B3 bootstrap links use isolated homes."""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def test_update_agy_without_claude(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    release = tmp_path / "releases/hw-run-release-0123abcd-test"
    plugin = release / "tools/agy-plugins/hw-run/plugin.json"
    plugin.parent.mkdir(parents=True)
    plugin.write_text("{}")
    binary = tmp_path / "bin/hw-run"
    binary.parent.mkdir()
    binary.symlink_to(release / "bin/hw-run")
    monkeypatch.setenv("HW_RUN_LINK", str(binary))
    (tmp_path / ".gemini/config/plugins").mkdir(parents=True)
    loader = importlib.machinery.SourceFileLoader("hw_update_wave_b3", str(REPO / "bin/hw-update"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    updater = module.Updater(tmp_path)
    updater.step_plugins()
    stable = release.parent / "hw-run-current"
    assert stable.resolve() == release
    assert os.readlink(tmp_path / ".gemini/config/plugins/hw-run") == str(stable / "tools/agy-plugins/hw-run")


def test_bootstrap_selects_all_three_skill_links(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    custom_codex = tmp_path / "custom-codex"
    env = dict(os.environ, HOME=str(home), CODEX_HOME=str(custom_codex), AGENTS_HOME=str(REPO),
               BOOTSTRAP_ONLY="skills/own", BOOTSTRAP_LINKS_ONLY="1")
    result = subprocess.run(["bash", str(REPO / "install/bootstrap.sh")],
                            env=env, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    for link in (home / ".claude/skills/own", custom_codex / "skills/own",
                 home / ".gemini/config/skills/own"):
        assert link.is_symlink()
        assert link.resolve() == REPO / "skills/own"
    assert not (home / ".agents").exists()


@pytest.fixture
def three_shells(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HW_UPDATE_SKIP_CODEX_CLI", "1")
    release = tmp_path / "releases/hw-run-release-0123abcd-test"
    for rel in ("tools/claude-plugins/.claude-plugin/marketplace.json",
                "tools/agy-plugins/hw-run/plugin.json",
                "tools/codex-plugins/.agents/plugins/marketplace.json",
                "tools/codex-plugins/hw-run/.codex-plugin/plugin.json"):
        path = release / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    roles = Path("tools/codex-plugins/hw-run/agents")
    shutil.copytree(REPO / roles, release / roles)
    (release / "RELEASE_SHA").write_bytes(subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "HEAD"]))
    binary = home / "bin/hw-run"
    binary.parent.mkdir()
    binary.symlink_to(release / "bin/hw-run")
    monkeypatch.setenv("HW_RUN_LINK", str(binary))
    (home / ".gemini/config/plugins").mkdir(parents=True)
    (home / ".codex").mkdir()
    (home / ".codex/config.toml").touch()
    settings = home / ".claude/settings.json"
    known = home / ".claude/plugins/known_marketplaces.json"
    settings.parent.mkdir()
    known.parent.mkdir()
    settings.write_text(json.dumps({"extraKnownMarketplaces": {"hw-run-tools": {"source": {"path": "old"}}}}))
    known.write_text(json.dumps({"hw-run-tools": {"source": {"path": "old"}, "installLocation": "old"}}))
    loader = importlib.machinery.SourceFileLoader("hw_update_three", str(REPO / "bin/hw-update"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return home, release, settings, known, module, module.Updater(REPO)


def test_update_all_dry_run_and_repeat(three_shells, capsys):
    home, release, settings, known, module, updater = three_shells
    stable = release.parent / "hw-run-current"
    links = {
        home / ".gemini/config/plugins/hw-run": "tools/agy-plugins/hw-run",
        home / ".codex/hw-run-plugins": "tools/codex-plugins",
    }
    sources = release / "tools/codex-plugins/hw-run/agents"
    roles = {home / ".codex/agents" / source.name: source.read_bytes() for source in sources.glob("*.toml")}
    before = (settings.read_bytes(), known.read_bytes())
    updater.apply = False
    updater.step_plugins()
    out = capsys.readouterr().out
    assert "dry-run" in out and "settings.json" in out and "known_marketplaces.json" in out
    assert all(str(path) in out for path in (*links, *roles))
    assert not stable.exists() and all(not os.path.lexists(path) for path in (*links, *roles))
    assert (settings.read_bytes(), known.read_bytes()) == before
    updater.apply = True
    updater.step_plugins()
    updater.summary()
    assert "--rollback-release" in capsys.readouterr().out
    assert stable.resolve() == release
    for link, rel in links.items():
        assert os.readlink(link) == str(stable / rel)
    assert len(roles) == 2
    for role, expected in roles.items():
        with os.fdopen(os.open(role, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            assert stream.read() == expected
    role_ids = {role: role.stat().st_ino for role in roles}
    assert json.loads(settings.read_text())["extraKnownMarketplaces"]["hw-run-tools"]["source"]["path"] == str(stable / "tools/claude-plugins")
    assert json.loads(known.read_text())["hw-run-tools"]["installLocation"] == str(stable / "tools/claude-plugins")
    updater.step_plugins()
    assert "SKIP plugins" in capsys.readouterr().out
    assert {role: role.stat().st_ino for role in roles} == role_ids
    assert module.Updater(REPO).rollback_release(updater.release_receipt) == 0
    assert not stable.is_symlink() and all(not os.path.lexists(path) for path in (*links, *roles))
    assert (settings.read_bytes(), known.read_bytes()) == before


@pytest.mark.parametrize("rel", [".gemini/config/plugins/hw-run", ".codex/agents/hw-run-job.toml",
                                   ".codex/agents/hw-run-job-fallback.toml", ".codex/hw-run-plugins"])
@pytest.mark.parametrize("kind", ["file", "directory", "foreign"])
def test_conflicting_plugin_link_preserves_all(three_shells, rel, kind):
    home, release, settings, known, module, updater = three_shells
    link = home / rel
    link.parent.mkdir(parents=True, exist_ok=True)
    if kind == "file":
        link.write_text("foreign")
    elif kind == "directory":
        link.mkdir()
    else:
        link.symlink_to(home / "foreign")
    before = (settings.read_bytes(), known.read_bytes())
    with pytest.raises(module.StepFail):
        updater.step_plugins()
    assert not (release.parent / "hw-run-current").is_symlink()
    assert (settings.read_bytes(), known.read_bytes()) == before
    if kind == "foreign":
        assert os.readlink(link) == str(home / "foreign")
    elif kind == "directory":
        assert link.is_dir() and not link.is_symlink()
    else:
        assert link.read_text() == "foreign"


def test_role_link_to_other_shipped_role_is_foreign(three_shells):
    home, release, settings, known, module, updater = three_shells
    stable = release.parent / "hw-run-current"
    stable.symlink_to(release)
    role = home / ".codex/agents/hw-run-job.toml"
    role.parent.mkdir()
    target = stable / "tools/codex-plugins/hw-run/agents/hw-run-job-fallback.toml"
    role.symlink_to(target)
    with pytest.raises(module.StepFail, match="чужая ссылка роли"):
        updater.step_plugins()
    assert os.readlink(role) == str(target)
    assert not (home / ".codex/hw-run-plugins").exists()


def test_refuses_unverified_release_role_before_publication(three_shells):
    home, release, settings, known, module, updater = three_shells
    (release / "tools/codex-plugins/hw-run/agents/hw-run-job.toml").write_bytes(b"# changed in release\n")
    with pytest.raises(module.StepFail, match="не совпадает с Git-деревом"):
        updater.step_plugins()
    assert not (release.parent / "hw-run-current").exists()
    assert not (home / ".codex/agents").exists()


def test_role_first_install_does_not_replace_concurrent_file(three_shells, monkeypatch):
    home, release, settings, known, module, updater = three_shells
    agents = home / ".codex/agents"
    primary, fallback = (agents / name for name in ("hw-run-job.toml", "hw-run-job-fallback.toml"))
    link = os.link

    def concurrent_create(src, dst):
        if dst == fallback:
            assert primary.is_file() and not primary.is_symlink()
            dst.write_bytes(b"# concurrent foreign role\n")
        return link(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "link", concurrent_create)
        with pytest.raises(module.StepFail, match="роль изменена другим процессом"):
            updater.step_plugins()
    assert not os.path.lexists(primary)
    assert fallback.read_bytes() == b"# concurrent foreign role\n"
    assert list(agents.iterdir()) == [fallback]
    receipt = updater.release_receipt
    assert module.Updater(REPO).rollback_release(receipt) == 1
    assert fallback.read_bytes() == b"# concurrent foreign role\n"
    fallback.unlink()
    assert module.Updater(REPO).rollback_release(receipt) == 0
    assert not (release.parent / "hw-run-current").exists()


def test_role_rollback_cleans_interrupted_first_install(three_shells):
    home, release, settings, known, module, updater = three_shells
    updater.step_plugins()
    receipt = updater.release_receipt
    path, before, _, _, staged = json.loads(receipt.read_bytes())["roles"][0]
    assert before is None
    os.link(path, staged)  # process stopped after no-clobber publication, before temp unlink
    assert module.Updater(REPO).rollback_release(receipt) == 0
    assert not os.path.lexists(path) and not os.path.lexists(staged)


def test_late_failure_restores_all_links_and_json(three_shells, monkeypatch):
    home, release, settings, known, module, updater = three_shells
    before = (settings.read_bytes(), known.read_bytes())
    (home / ".gemini/config/plugins").rmdir()
    monkeypatch.setattr(module.shutil, "which", lambda name: "/fake/agy" if name == "agy" else None)
    write = updater._atomic_write
    def fail_known(path, content, mode):
        if path == known:
            raise OSError("injected failure")
        write(path, content, mode)
    monkeypatch.setattr(updater, "_atomic_write", fail_known)
    with pytest.raises(module.StepFail):
        updater.step_plugins()
    assert (settings.read_bytes(), known.read_bytes()) == before
    for link in (release.parent / "hw-run-current", home / ".gemini/config/plugins/hw-run",
                 home / ".codex/agents/hw-run-job.toml", home / ".codex/agents/hw-run-job-fallback.toml",
                 home / ".codex/hw-run-plugins"):
        assert not os.path.lexists(link)
    assert not (home / ".codex/agents").exists()
    assert not (home / ".gemini/config/plugins").exists()


def test_repoint_then_failure_restores_previous_targets(three_shells, monkeypatch):
    home, release, settings, known, module, updater = three_shells
    old_release = release.parent / "hw-run-release-deadbeef-old"
    old_release.mkdir()
    stable = release.parent / "hw-run-current"
    stable.symlink_to(old_release)
    agy = home / ".gemini/config/plugins/hw-run"
    agy.parent.mkdir(exist_ok=True)
    previous = old_release / "tools/agy-plugins/hw-run"
    agy.symlink_to(previous)
    role = home / ".codex/agents/hw-run-job.toml"
    role.parent.mkdir()
    target = os.path.relpath(stable / "tools/codex-plugins/hw-run/agents" / role.name, role.parent)
    role.symlink_to(target)
    before = (settings.read_bytes(), known.read_bytes())
    write = updater._atomic_write
    def fail_known(path, content, mode):
        if path == known:
            raise OSError("injected failure")
        write(path, content, mode)
    monkeypatch.setattr(updater, "_atomic_write", fail_known)
    with pytest.raises(module.StepFail):
        updater.step_plugins()
    assert os.readlink(stable) == str(old_release)
    assert os.readlink(agy) == str(previous)
    assert (settings.read_bytes(), known.read_bytes()) == before
    assert os.readlink(role) == target
    assert not os.path.lexists(role.with_name("hw-run-job-fallback.toml"))


def test_custom_codex_home_and_skills_only_are_not_installations(three_shells, monkeypatch, tmp_path):
    home, release, settings, known, module, updater = three_shells
    settings.unlink()
    known.unlink()
    (home / ".gemini/config/plugins").rmdir()
    custom = tmp_path / "custom-codex"
    monkeypatch.setenv("CODEX_HOME", str(custom))
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    env = dict(os.environ, AGENTS_HOME=str(REPO), BOOTSTRAP_ONLY="skills/own", BOOTSTRAP_LINKS_ONLY="1")
    subprocess.run(["bash", str(REPO / "install/bootstrap.sh")], env=env, check=True, capture_output=True)
    updater.step_plugins()
    assert not (home / ".gemini/config/plugins").exists()
    assert not (custom / "agents").exists()
    (custom / "config.toml").touch()
    updater.step_plugins()
    assert (custom / "agents/hw-run-job.toml").is_file()
    assert not (custom / "agents/hw-run-job.toml").is_symlink()


def test_skip_codex_cli_still_publishes_courier(three_shells, monkeypatch, tmp_path):
    home, release, settings, known, module, updater = three_shells
    log = tmp_path / "calls"
    executable = tmp_path / "codex"
    executable.write_text(f'#!/bin/sh\ntouch "{log}"\nexit 1\n')
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    updater.step_plugins()
    assert not log.exists()
    role = home / ".codex/agents/hw-run-job.toml"
    assert role.is_file() and not role.is_symlink()
    assert (home / ".codex/config.toml").read_bytes() == b""


def test_codex_without_claude_or_agy(three_shells, capsys):
    home, release, settings, known, module, updater = three_shells
    settings.unlink()
    known.unlink()
    (home / ".gemini/config/plugins").rmdir()
    updater.step_plugins()
    stable = release.parent / "hw-run-current"
    assert stable.resolve() == release
    role = home / ".codex/agents/hw-run-job.toml"
    assert not role.is_symlink()
    assert role.read_bytes() == (release / "tools/codex-plugins/hw-run/agents" / role.name).read_bytes()
    updater.step_plugins()
    assert "SKIP plugins" in capsys.readouterr().out


def test_bootstrap_skill_rollback_restores_owned_file(tmp_path):
    home = tmp_path / "home"
    root = tmp_path / "checkout"
    (root / "skills/own").mkdir(parents=True)
    original = home / ".claude/skills/own"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"# contour:own\noriginal bytes\n")
    original.chmod(0o640)
    shim = tmp_path / "shim"
    shim.mkdir()
    ln = shim / "ln"
    real_ln = shutil.which("ln")
    ln.write_text(f'#!/bin/sh\ncase "$*" in *gemini*) exit 1;; esac\nexec "{real_ln}" "$@"\n')
    ln.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "CODEX_HOME"}
    env.update(HOME=str(home), AGENTS_HOME=str(root), BOOTSTRAP_ONLY="skills/own",
               BOOTSTRAP_LINKS_ONLY="1", PATH=f"{shim}:{os.environ['PATH']}")
    result = subprocess.run(["bash", str(REPO / "install/bootstrap.sh")], env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert not original.is_symlink() and original.read_bytes() == b"# contour:own\noriginal bytes\n"
    assert original.stat().st_mode & 0o777 == 0o640
    assert not list(home.rglob("*.bootstrap-backup.*"))
    assert not (home / ".codex/skills/own").exists()


def test_interrupted_bootstrap_keeps_owned_skill_preimage_outside_skills(tmp_path):
    home = tmp_path / "home"
    root = tmp_path / "checkout"
    (root / "skills/own").mkdir(parents=True)
    original = home / ".claude/skills/own"
    original.parent.mkdir(parents=True)
    raw = b"# contour:own\noriginal bytes\n"
    original.write_bytes(raw)
    original.chmod(0o640)
    sync = root / "install/sync"
    sync.parent.mkdir()
    sync.write_text('#!/bin/sh\nkill -TERM "$PPID"\n')
    sync.chmod(0o700)
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "AGENTS_HOME": str(root), "BOOTSTRAP_ONLY": "skills/own"}
    result = subprocess.run(["bash", str(REPO / "install/bootstrap.sh")], env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode != 0 and original.is_symlink()
    backup, = original.parent.parent.rglob("*.bootstrap-backup.*/original")
    assert original.parent not in backup.parents
    assert backup.read_bytes() == raw and backup.stat().st_mode & 0o777 == 0o640
    assert backup.parent.stat().st_mode & 0o777 == 0o700


def test_bootstrap_rollback_preserves_replaced_link(tmp_path):
    home = tmp_path / "home"
    root = tmp_path / "checkout"
    (root / "skills/own").mkdir(parents=True)
    shim = tmp_path / "shim"
    shim.mkdir()
    ln = shim / "ln"
    real_ln = shutil.which("ln")
    codex = home / ".codex/skills/own"
    ln.write_text(f'#!/bin/sh\ncase "$*" in *gemini*) rm -f "{codex}"; "{real_ln}" -s foreign "{codex}"; exit 1;; esac\nexec "{real_ln}" "$@"\n')
    ln.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "CODEX_HOME"}
    env.update(HOME=str(home), AGENTS_HOME=str(root), BOOTSTRAP_ONLY="skills/own",
               BOOTSTRAP_LINKS_ONLY="1", PATH=f"{shim}:{os.environ['PATH']}")
    result = subprocess.run(["bash", str(REPO / "install/bootstrap.sh")], env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert codex.is_symlink() and os.readlink(codex) == "foreign"


def test_bootstrap_adopt_repeated_source_rolls_back(tmp_path):
    home = tmp_path / "home"
    root = tmp_path / "checkout"
    (root / "skills/own").mkdir(parents=True)
    links = [home / rel for rel in (".claude/skills/own", ".codex/skills/own", ".gemini/config/skills/own")]
    for link in links:
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to("../../previous")
    shim = tmp_path / "shim"
    shim.mkdir()
    python = shim / "python3"
    real_python = shutil.which("python3")
    python.write_text(f'#!/bin/sh\ncase "$*" in *gemini*) exit 1;; esac\nexec "{real_python}" "$@"\n')
    python.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "CODEX_HOME"}
    env.update(HOME=str(home), AGENTS_HOME=str(root), BOOTSTRAP_ONLY="skills/own", ADOPT_LINKS="1",
               BOOTSTRAP_LINKS_ONLY="1", PATH=f"{shim}:{os.environ['PATH']}")
    result = subprocess.run(["bash", str(REPO / "install/bootstrap.sh")], env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert all(link.is_symlink() and os.readlink(link) == "../../previous" for link in links)
    assert not list(home.rglob("*.bootstrap-new.*"))


def test_bootstrap_all_links_and_conflict(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("BOOTSTRAP_ONLY", "CODEX_HOME", "ADOPT_LINKS")}
    env.update(HOME=str(home), AGENTS_HOME=str(REPO), BOOTSTRAP_LINKS_ONLY="1")
    conflict = home / ".gemini/config/skills/own"
    conflict.parent.mkdir(parents=True)
    conflict.write_text("foreign")
    run = lambda: subprocess.run(["bash", str(REPO / "install/bootstrap.sh")], env=env, capture_output=True, text=True)
    refused = run()
    assert refused.returncode != 0 and conflict.read_text() == "foreign"
    assert not (home / ".claude").exists() and not (home / ".agents").exists()
    conflict.unlink()
    result = run()
    assert result.returncode == 0, result.stdout + result.stderr
    for rel in (".claude/skills/own", ".codex/skills/own", ".gemini/config/skills/own"):
        assert (home / rel).resolve() == REPO / "skills/own"
    for shell in ("claude", "agy", "codex"):
        assert (home / f".agents/{shell}-plugins").resolve() == REPO / f"tools/{shell}-plugins"
