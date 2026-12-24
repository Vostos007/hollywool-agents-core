"""bin/hw-update: обновление общих решений одной командой (решение владельца 29.10).

Скрипт гоняется по-настоящему, но целиком в песочнице: голый origin плюс клон,
HOME и каталог релизов в tmp, bootstrap подменён фейком через
HW_UPDATE_BOOTSTRAP. Настоящие HOME, ~/.claude, ~/.codex и ~/.local/bin
тесты не трогают: subprocess получает явные временные пути.
"""
import json
import shutil
import sys
import os
import shlex
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "bin" / "hw-update"

LIST_OK = '#!/bin/sh\ncase "$1" in --help) exit 0;; *) exit 1;; esac\n' # проверка здоровья только читает: любой другой вызов — сбой
LIST_BROKEN = "#!/bin/sh\nexit 1\n"
AGY_MANIFEST = "tools/agy-plugins/hw-run/plugin.json"
CODEX_MARKET = "tools/codex-plugins/.agents/plugins/marketplace.json"
CODEX_MANIFEST = "tools/codex-plugins/hw-run/.codex-plugin/plugin.json"
CODEX_ROLE = "tools/codex-plugins/hw-run/agents/hw-run-job.toml"
CODEX_FALLBACK = "tools/codex-plugins/hw-run/agents/hw-run-job-fallback.toml"


def commit_native_payload(rig, *, missing=None):
    payload = {
        AGY_MANIFEST: "{}\n", CODEX_MARKET: "{}\n", CODEX_ROLE: 'name = "fixture"\n',
        CODEX_FALLBACK: 'name = "fallback"\n', CODEX_MANIFEST: '{"name":"hw-run","version":"1.0.0"}\n',
    }
    for name, content in payload.items():
        if name != missing:
            path = rig.clone / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            rig.git(rig.clone, "add", name)
    rig.git(rig.clone, "commit", "-m", "native plugin fixture")

def git(cwd, *args, env=None):
    command = ["git"]
    if cwd is not None:
        command += ["-C", str(cwd)]
    result = subprocess.run([*command, *args], capture_output=True, text=True, env=env)
    if result.returncode:
        raise AssertionError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout.strip()


class Rig:
    """Голый origin + клон agents (ветка main) + tmp HOME и каталог релизов."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.origin = tmp_path / "origin.git"
        self.clone = tmp_path / "agents"
        self.releases = tmp_path / "releases"
        self.marker = tmp_path / "bootstrap-called.txt"
        self.fake_bootstrap = tmp_path / "fake_bootstrap.sh"
        (self.home / ".local" / "bin").mkdir(parents=True)
        self.releases.mkdir()
        self.fake_bootstrap.write_text(
            "#!/usr/bin/env bash\nprintf '%s' \"$AGENTS_HOME\" > " + shlex.quote(str(self.marker)) + "\n"
        )
        self.git(None, "init", "--bare", "-b", "main", str(self.origin))
        self.git(None, "clone", str(self.origin), str(self.clone))
        (self.clone / "bin").mkdir()
        shutil.copy2(SCRIPT, self.clone / "bin" / "hw-update")
        # сторож читает отметку через orchestration/agents_home.py своего чекаута (29.10)
        (self.clone / "orchestration").mkdir()
        shutil.copy2(REPO_ROOT / "orchestration" / "agents_home.py",
                     self.clone / "orchestration" / "agents_home.py")
        live = self.home / ".config" / "hollywool-agents" / "home"
        live.parent.mkdir(parents=True)
        live.symlink_to(self.clone)
        self.commit("bin/hw-run", LIST_OK, "init", mode=0o755)
        self.git(self.clone, "push", "-u", "origin", "main")

    def env(self):
        base = {k: v for k, v in os.environ.items() if k not in {"CODEX_HOME", "CLAUDE_CONFIG_DIR"}}
        return {**base,
                "HOME": str(self.home),
                "AGENTS_HOME": str(self.clone),
                "HW_RUN_LINK": str(self.link()),
                "HW_RUN_RELEASES": str(self.releases),
                "TRUTHSOURCE_LINK": str(self.tmp / "truthsource"),
                "HW_UPDATE_BOOTSTRAP": str(self.fake_bootstrap),
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}

    def git(self, cwd, *args):
        return git(cwd, *args, env=self.env())

    def commit(self, relpath, text, msg, mode=None, repo=None):
        repo = Path(repo) if repo else self.clone
        path = repo / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if mode is not None:
            path.chmod(mode)
        self.git(repo, "add", relpath)
        self.git(repo, "commit", "-m", msg)

    def pusher(self):
        path = self.tmp / "pusher"
        self.git(None, "clone", str(self.origin), str(path))
        return path

    def push_upstream_commit(self):
        pusher = self.pusher()
        self.commit("docs/upstream.md", "note\n", "upstream work", repo=pusher)
        self.git(pusher, "push", "origin", "main")
        return self.git(pusher, "rev-parse", "HEAD")

    def make_release(self, sha, script=LIST_OK, date="20260101"):
        release = self.releases / f"hw-run-release-{sha[:8]}-{date}"
        (release / "bin").mkdir(parents=True)
        entry = release / "bin" / "hw-run"
        entry.write_text(script)
        entry.chmod(0o755)
        (release / "RELEASE_SHA").write_text(sha + "\n")
        return release

    def link(self):
        return self.home / ".local" / "bin" / "hw-run"


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def run_update(rig, monkeypatch, *args, env_override=None, script=None):
    env = rig.env()
    if env_override:
        env.update(env_override)
    result = subprocess.run([sys.executable, str(script or rig.clone / "bin" / "hw-update"), *args],
                            env=env, capture_output=True, text=True)
    print(result.stdout, end="")
    return result.returncode


# --- наряд 29.10: сторож по отметке, bootstrap-шаг с ADOPT_LINKS -------------

def test_divergent_live_refusal_prints_both_paths_and_hint(rig, monkeypatch, capsys):
    other = rig.pusher()
    (other / "bin").mkdir(exist_ok=True)
    (other / "orchestration").mkdir(exist_ok=True)
    shutil.copy2(SCRIPT, other / "bin" / "hw-update")
    shutil.copy2(REPO_ROOT / "orchestration" / "agents_home.py",
                 other / "orchestration" / "agents_home.py")
    rc = run_update(rig, monkeypatch, script=other / "bin" / "hw-update")
    out = capsys.readouterr().out
    assert rc == 2
    assert "FAIL: hw-update запускается только из живого чекаута" in out
    assert "живая папка по отметке:" in out and str(rig.clone) in out
    assert "запущено из:" in out and str(other) in out
    assert f"исправление: запусти {rig.clone}/bin/hw-update" in out
    assert f"{other}/bin/hw-home set {other}" in out


def test_broken_marker_refusal_names_reason_and_set_hint(rig, monkeypatch, capsys):
    marker = rig.home / ".config" / "hollywool-agents" / "home"
    marker.unlink()
    marker.symlink_to(rig.tmp / "нет-такого")
    rc = run_update(rig, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 2
    assert "битая" in out and f"{rig.clone}/bin/hw-home set" in out


def test_bootstrap_step_passes_adopt_links(rig, monkeypatch, capsys):
    rig.fake_bootstrap.write_text(
        "#!/usr/bin/env bash\nprintf '%s' \"$AGENTS_HOME|${ADOPT_LINKS-unset}\" > "
        + shlex.quote(str(rig.marker)) + "\n")
    assert run_update(rig, monkeypatch, env_override={"ADOPT_LINKS": "0"}) == 0
    assert rig.marker.read_text() == f"{rig.clone}|0"
    assert run_update(rig, monkeypatch) == 0, capsys.readouterr().out
    assert rig.marker.read_text() == f"{rig.clone}|unset"


def test_update_after_set_requires_adopt_and_preserves_links_on_refusal(rig, monkeypatch, capsys):
    old = rig.tmp / "old"
    (old / ".git").mkdir(parents=True)
    (old / "orchestration").mkdir()
    (old / "hooks").mkdir()
    (rig.clone / "hooks").mkdir()
    (rig.clone / "skills" / "vendor").mkdir(parents=True)
    (rig.clone / "install").mkdir()
    (rig.clone / "CANON.md").write_text("# CANON (1c-canonical-kernel-sentinel)\n")
    for name in ("sync", "check", "instructions.py", "bootstrap.sh"):
        shutil.copy2(REPO_ROOT / "install" / name, rig.clone / "install" / name)
    shutil.copy2(REPO_ROOT / "bin" / "hw-home", rig.clone / "bin" / "hw-home")
    (old / "bin").mkdir()
    (old / "install").mkdir()
    for name in ("hw-update", "hw-run", "hw-home"):
        (old / "bin" / name).write_text("fixture")
    (old / "install" / "bootstrap.sh").write_text("fixture")
    (old / "orchestration" / "agents_home.py").write_text("fixture")
    marker = rig.home / ".config" / "hollywool-agents" / "home"
    marker.unlink()
    marker.symlink_to(old)
    hooks = rig.home / ".claude" / "hooks"
    hooks.parent.mkdir(parents=True)
    hooks.symlink_to(old / "hooks")
    foreign = rig.tmp / "foreign"
    foreign.mkdir()
    vendor = rig.home / ".claude" / "skills" / "vendor"
    vendor.parent.mkdir(parents=True)
    vendor.symlink_to(foreign)
    cli = REPO_ROOT / "orchestration" / "agents_home.py"
    result = subprocess.run([sys.executable, str(cli), "set", str(rig.clone)],
                            env=rig.env(), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not (marker.parent / "previous-home").exists()
    before = {p: os.readlink(p) for p in (marker, hooks, vendor)}
    env = {"HW_UPDATE_BOOTSTRAP": str(REPO_ROOT / "install" / "bootstrap.sh")}
    assert run_update(rig, monkeypatch, env_override=env) == 1
    assert "FAIL bootstrap" in capsys.readouterr().out
    assert {p: os.readlink(p) for p in before} == before
    assert run_update(rig, monkeypatch, env_override={**env, "ADOPT_LINKS": "1"}) == 0, capsys.readouterr().out
    assert hooks.resolve() == old / "hooks"  # записи hooks:$HOME/.claude/hooks в карте нет - ссылка не тронута
    assert vendor.resolve() == rig.clone / "skills" / "vendor"
    assert marker.resolve() == rig.clone


@pytest.mark.parametrize("args", [(), ("--dry-run",)])
def test_non_live_checkout_refuses_without_touching_link(rig, monkeypatch, capsys, args):
    other = rig.pusher()
    (other / "bin").mkdir(exist_ok=True)
    shutil.copy2(SCRIPT, other / "bin" / "hw-update")
    old = rig.make_release("b" * 40)
    rig.link().symlink_to(old / "bin" / "hw-run")
    before = os.readlink(rig.link())
    rc = run_update(rig, monkeypatch, *args, script=other / "bin" / "hw-update")
    assert rc == 2
    assert "FAIL: hw-update запускается только из живого чекаута" in capsys.readouterr().out
    assert os.readlink(rig.link()) == before


# --- agents: перемотка -------------------------------------------------------

def test_fast_forward_prints_old_and_new_sha(rig, monkeypatch, capsys):
    old = rig.git(rig.clone, "rev-parse", "HEAD")
    new = rig.push_upstream_commit()
    rc = run_update(rig, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 0
    assert f"OK agents: {old} -> {new}" in out
    assert rig.git(rig.clone, "rev-parse", "HEAD") == new
    assert rig.marker.read_text() == str(rig.clone)  # bootstrap получил AGENTS_HOME


def test_dirty_checkout_fails_and_next_steps_do_not_run(rig, monkeypatch, capsys):
    (rig.clone / "bin" / "hw-run").write_text("changed\n")
    rc = run_update(rig, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL agents" in out
    assert not rig.marker.exists()
    for step in ("bootstrap", "hw-run", "truthsource", "plugins"):
        assert f"SKIP {step}: не выполнялся" in out


def test_wrong_branch_fails_with_hint(rig, monkeypatch, capsys):
    rig.git(rig.clone, "switch", "-c", "feature")
    rc = run_update(rig, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL agents" in out
    assert "git switch main" in out
    assert not rig.marker.exists()


def test_detached_head_behind_origin_main_fast_forwards(rig, monkeypatch, capsys):
    """Живой чекаут — отсоединённый worktree (ветку main держит другой чекаут): HEAD — предок
    origin/main, перемотка идёт и HEAD остаётся отсоединённым на origin/main."""
    old = rig.git(rig.clone, "rev-parse", "HEAD")
    rig.git(rig.clone, "switch", "--detach")
    new = rig.push_upstream_commit()
    rc = run_update(rig, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert f"OK agents: {old} -> {new}" in out
    assert rig.git(rig.clone, "rev-parse", "HEAD") == new
    assert rig.git(rig.clone, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"  # ветку не трогали


def test_detached_head_with_local_commit_fails(rig, monkeypatch, capsys):
    """Отсоединённый HEAD с коммитом не из origin/main — отказ без перемотки."""
    rig.git(rig.clone, "switch", "--detach")
    rig.commit("local.md", "l\n", "local work")
    rig.push_upstream_commit()
    local_head = rig.git(rig.clone, "rev-parse", "HEAD")
    rc = run_update(rig, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL agents" in out
    assert rig.git(rig.clone, "rev-parse", "HEAD") == local_head


def test_diverged_branch_fails(rig, monkeypatch, capsys):
    rig.commit("local.md", "l\n", "local work")
    rig.push_upstream_commit()
    local_head = rig.git(rig.clone, "rev-parse", "HEAD")
    rc = run_update(rig, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL agents" in out
    assert rig.git(rig.clone, "rev-parse", "HEAD") == local_head  # перемотки не было


def test_dry_run_changes_nothing(rig, monkeypatch, capsys):
    rig.push_upstream_commit()  # обновление есть, но применяться не должно
    old_head = rig.git(rig.clone, "rev-parse", "HEAD")
    old_remote_ref = rig.git(rig.clone, "rev-parse", "origin/main")
    rc = run_update(rig, monkeypatch, "--dry-run")
    out = capsys.readouterr().out
    assert rc == 0
    assert "dry-run" in out
    assert rig.git(rig.clone, "rev-parse", "HEAD") == old_head
    assert rig.git(rig.clone, "rev-parse", "origin/main") == old_remote_ref  # fetch не гонялся
    assert not rig.marker.exists()
    assert list(rig.releases.iterdir()) == []
    assert not rig.link().is_symlink()


def test_skip_flag_skips_named_step(rig, monkeypatch, capsys):
    rc = run_update(rig, monkeypatch, "--skip", "bootstrap")
    out = capsys.readouterr().out
    assert rc == 0
    assert "SKIP bootstrap: --skip" in out
    assert not rig.marker.exists()
    assert "SKIP plugins" in out


# --- hw-run: релиз и ссылка --------------------------------------------------

def test_new_release_created_link_switched_rollback_names_old_target(rig, monkeypatch, capsys):
    old_release = rig.make_release("b" * 40)
    rig.link().symlink_to(old_release / "bin" / "hw-run")
    head = rig.git(rig.clone, "rev-parse", "HEAD")
    rc = run_update(rig, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 0
    new_release = rig.releases / f"hw-run-release-{head[:8]}-{time.strftime('%Y%m%d')}"
    assert (new_release / "RELEASE_SHA").read_text().strip() == head
    assert os.path.realpath(rig.link()) == str(new_release / "bin" / "hw-run")
    assert f"откат: ln -sfn {old_release / 'bin' / 'hw-run'} {rig.link()}" in out


def test_existing_release_is_never_deleted(rig, monkeypatch, capsys):
    head = rig.git(rig.clone, "rev-parse", "HEAD")
    old = rig.make_release("c" * 40)
    rig.link().symlink_to(old / "bin" / "hw-run")
    existing = rig.make_release(head, date=time.strftime('%Y%m%d'))
    sentinel = existing / "sentinel"
    sentinel.write_text("keep")
    assert run_update(rig, monkeypatch) == 0, capsys.readouterr().out  # новый выпуск встаёт рядом (#946)
    assert sentinel.read_text() == "keep"
    installed = Path(os.readlink(rig.link())).parents[1]
    assert installed.name.startswith(existing.name + "-") and not (installed / "sentinel").exists()


def test_hw_run_skips_when_head_matches_release(rig, monkeypatch, capsys):
    head = rig.git(rig.clone, "rev-parse", "HEAD")
    release = rig.make_release(head)
    rig.link().symlink_to(release / "bin" / "hw-run")
    rc = run_update(rig, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 0
    assert "SKIP hw-run" in out
    assert os.path.realpath(rig.link()) == str(release / "bin" / "hw-run")
    assert [p.name for p in rig.releases.iterdir()] == [release.name]  # нового релиза нет


def test_broken_hw_run_list_leaves_link_untouched(rig, monkeypatch, capsys):
    rig.commit("bin/hw-run", LIST_BROKEN, "break list check")
    rig.git(rig.clone, "push", "origin", "main")
    old_release = rig.make_release("c" * 40)
    rig.link().symlink_to(old_release / "bin" / "hw-run")
    rc = run_update(rig, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL hw-run" in out
    assert os.path.realpath(rig.link()) == str(old_release / "bin" / "hw-run")
    assert "откат:" not in out  # ссылку не переключали — строка отката не печатается
    assert [p.name for p in rig.releases.iterdir()] == [old_release.name]  # мусор не остался


def test_missing_link_without_releases_env_fails(rig, monkeypatch, capsys):
    rc = run_update(rig, monkeypatch, "--skip", "bootstrap", env_override={"HW_RUN_RELEASES": ""})
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAIL hw-run" in out
    assert "HW_RUN_RELEASES" in out  # подсказка, как указать каталог релизов


# --- truthsource и plugins ---------------------------------------------------

def test_truthsource_without_link_skips_and_plugins_still_runs(rig, monkeypatch, capsys):
    rc = run_update(rig, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 0
    assert "SKIP truthsource" in out
    assert "SKIP plugins" in out


def test_switched_link_failure_rolls_back(rig, monkeypatch, capsys):
    old = rig.make_release("d" * 40)
    rig.link().symlink_to(old / "bin" / "hw-run")
    # Проходит во временном каталоге (.hw-run-release-*), падает в опубликованном релизе.
    script = '#!/bin/sh\ncase "$0" in */.hw-run-release-*) exit 0;; *) exit 1;; esac\n'
    rig.commit("bin/hw-run", script, "fail through link", mode=0o755)
    rig.git(rig.clone, "push", "origin", "main")
    assert run_update(rig, monkeypatch) == 1
    assert "FAIL hw-run" in capsys.readouterr().out
    assert os.readlink(rig.link()) == str(old / "bin" / "hw-run")


def test_truthsource_ahead_refuses_and_prints_one_motor_rollback(rig, monkeypatch, capsys):
    old = rig.make_release("d" * 40) / "bin/hw-run"
    rig.link().symlink_to(old)
    ts = rig.pusher()
    rig.commit("local.md", "local", "local", repo=ts)
    assert run_update(rig, monkeypatch, env_override={"TRUTHSOURCE_LINK": str(ts)}) == 1
    out = capsys.readouterr().out
    assert "локальные коммиты не в origin" in out
    assert "шаг truthsource не выполнен, а hw-run уже на новом выпуске" in out
    rollback = f"ln -sfn {old} {rig.link()}"
    assert out.count(rollback) == 1
    assert f"откат: {rollback}\n" in out


def test_plugins_absent_skips_without_creating_settings(rig, monkeypatch, capsys):
    assert run_update(rig, monkeypatch) == 0
    out = capsys.readouterr().out
    assert "SKIP plugins" in out
    assert not (rig.home / ".claude").exists()
    assert "откат выпуска" not in out  # плагинов нет — общей строки отката нет


@pytest.mark.parametrize("missing,shell", [
    (AGY_MANIFEST, "AGY"), (CODEX_ROLE, "Codex"), (CODEX_MARKET, "Codex"),
    (CODEX_FALLBACK, "Codex"), (CODEX_MANIFEST, "Codex"),
])
@pytest.mark.parametrize("mode", [(), ("--dry-run",)])
def test_native_release_rejects_missing_artifact_before_switch(rig, monkeypatch, capsys, missing, shell, mode):
    old = rig.make_release(rig.git(rig.clone, "rev-parse", "HEAD"))
    rig.link().symlink_to(old / "bin/hw-run")
    stable = rig.releases / "hw-run-current"
    stable.symlink_to(old.name)
    (rig.home / ".gemini/antigravity-cli").mkdir(parents=True)
    (rig.home / ".codex/sessions").mkdir(parents=True)
    settings = rig.home / ".claude/settings.json"
    settings.parent.mkdir()
    before = b'{"extraKnownMarketplaces":{"hw-run-tools":{"source":{"path":"previous"}}}}\n'
    settings.write_bytes(before)
    commit_native_payload(rig, missing=missing)
    args = ("--skip", "agents", "--skip", "bootstrap", *mode)
    assert run_update(rig, monkeypatch, *args, env_override={"HW_UPDATE_SKIP_CODEX_CLI": "1"}) == 1
    out = capsys.readouterr().out
    assert shell in out and missing in out and "FAIL " in out
    assert os.readlink(rig.link()) == str(old / "bin/hw-run") and os.readlink(stable) == old.name
    assert set(rig.releases.iterdir()) == {old, stable}
    assert settings.read_bytes() == before and not (settings.parent / "backups").exists()
    assert not (rig.home / ".codex/agents").exists()
    assert not (rig.home / ".gemini/config").exists()


@pytest.mark.parametrize("selection", ["upgrade", "installed", "new-dir"])
def test_native_tree_is_checked_even_if_archive_omits_both_plugin_dirs(rig, monkeypatch, capsys, selection):
    old = rig.make_release(rig.git(rig.clone, "rev-parse", "HEAD"))
    rig.link().symlink_to(old / "bin/hw-run")
    (rig.home / ".codex/sessions").mkdir(parents=True)
    commit_native_payload(rig)
    rig.commit(".gitattributes", "tools/agy-plugins export-ignore\ntools/codex-plugins export-ignore\n", "truncate archive")
    args = ("--skip", "agents", "--skip", "bootstrap")
    env = {"HW_UPDATE_SKIP_CODEX_CLI": "1"}
    if selection == "installed":
        release = rig.make_release(rig.git(rig.clone, "rev-parse", "HEAD"))
        rig.link().unlink()
        rig.link().symlink_to(release / "bin/hw-run")
    elif selection == "new-dir":
        env["HW_RUN_RELEASES"] = str(rig.tmp / "not-yet-created/releases")
    before = os.readlink(rig.link()), set(rig.releases.iterdir()), set(rig.tmp.iterdir())
    assert run_update(rig, monkeypatch, *args, env_override=env) == 1
    assert CODEX_ROLE in capsys.readouterr().out
    assert (os.readlink(rig.link()), set(rig.releases.iterdir()), set(rig.tmp.iterdir())) == before
    assert not (rig.home / ".codex/agents").exists()


def test_removing_both_native_trees_does_not_make_a_legacy_release(rig, monkeypatch, capsys):
    commit_native_payload(rig)
    old = rig.make_release(rig.git(rig.clone, "rev-parse", "HEAD"))
    rig.link().symlink_to(old / "bin/hw-run")
    (rig.home / ".codex/sessions").mkdir(parents=True)
    rig.git(rig.clone, "rm", "-r", "tools/agy-plugins", "tools/codex-plugins")
    rig.git(rig.clone, "commit", "-m", "remove native trees")
    assert run_update(rig, monkeypatch, "--skip", "agents", "--skip", "bootstrap") == 1
    assert CODEX_ROLE in capsys.readouterr().out
    assert os.readlink(rig.link()) == str(old / "bin/hw-run") and set(rig.releases.iterdir()) == {old}


def test_known_legacy_release_skips_native_plugins(rig, monkeypatch, capsys):
    old = rig.make_release(rig.git(rig.clone, "rev-parse", "HEAD"))
    rig.link().symlink_to(old / "bin/hw-run")
    (rig.home / ".codex/sessions").mkdir(parents=True)
    (rig.home / ".gemini/antigravity-cli").mkdir(parents=True)
    commit_native_payload(rig)
    args = ("--skip", "agents", "--skip", "bootstrap", "--skip", "hw-run")
    assert run_update(rig, monkeypatch, *args, env_override={"HW_UPDATE_SKIP_CODEX_CLI": "1"}) == 0
    assert "SKIP plugins" in capsys.readouterr().out
    assert not (rig.releases / "hw-run-current").is_symlink()
    assert not (rig.home / ".codex/agents").exists()
    assert not (rig.home / ".gemini/config").exists()


@pytest.mark.parametrize("marker", ["sessions", "auth", "agy-cli", "bootstrap"])
def test_native_profiles_are_detected_only_in_their_config_roots(rig, monkeypatch, capsys, marker):
    codex = rig.tmp / "private-codex"
    codex.mkdir(mode=0o700)
    agy = rig.home / ".gemini"
    auth = codex / "auth.json"
    if marker == "auth":
        auth.touch(mode=0o000)
    elif marker == "sessions":
        (codex / "sessions").mkdir()
    elif marker == "agy-cli":
        (agy / "antigravity-cli").mkdir(parents=True)
    else:
        (codex / "skills").mkdir()
        (agy / "config/skills").mkdir(parents=True)
        auth.mkdir()  # a non-file auth marker must not count
    fake_bin = rig.tmp / "fake-bin"
    fake_bin.mkdir()
    fake_codex = fake_bin / "codex"
    fake_codex.write_text('#!/bin/sh\ntouch "$HOME/codex-called"\nexit 1\n')
    fake_codex.chmod(0o700)
    commit_native_payload(rig, missing=CODEX_ROLE if marker == "agy-cli" else AGY_MANIFEST)
    args = ("--skip", "agents", "--skip", "bootstrap")
    env = {"CODEX_HOME": str(codex), "HW_UPDATE_SKIP_CODEX_CLI": "1"} if marker != "bootstrap" else {
        "CODEX_HOME": str(codex), "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
    }
    assert run_update(rig, monkeypatch, *args, "--dry-run", env_override=env) == 0
    assert not os.path.lexists(rig.link()) and not list(rig.releases.iterdir())
    out = capsys.readouterr().out
    codex_present = marker in ("auth", "sessions")
    assert ("hw-run-plugins" in out) == codex_present
    assert ("config/plugins/hw-run" in out) == (marker == "agy-cli")
    assert run_update(rig, monkeypatch, *args, env_override=env) == 0
    assert (codex / "hw-run-plugins/.agents/plugins/marketplace.json").is_file() == codex_present
    assert (codex / "agents/hw-run-job.toml").is_file() == codex_present
    assert (agy / "config/plugins/hw-run/plugin.json").is_file() == (marker == "agy-cli")
    assert not (rig.home / ".codex").exists() and not (rig.home / "codex-called").exists()
    assert not (codex / "config.toml").exists()
    if marker == "auth":
        assert auth.stat().st_mode & 0o777 == 0o000


@pytest.mark.parametrize("legacy_target", ["stable-relative", "direct-release"])
def test_courier_upgrade_and_rollback_restore_link_and_old_file(rig, monkeypatch, capsys, legacy_target):
    commit_native_payload(rig)
    codex = rig.home / ".codex"
    (codex / "sessions").mkdir(parents=True)
    env = {"HW_UPDATE_SKIP_CODEX_CLI": "1"}
    args = ("--skip", "agents", "--skip", "bootstrap")
    assert run_update(rig, monkeypatch, *args, env_override=env) == 0
    capsys.readouterr()
    stable = rig.releases / "hw-run-current"
    old = stable.resolve()
    primary, fallback = (codex / "agents" / Path(rel).name for rel in (CODEX_ROLE, CODEX_FALLBACK))
    old_fallback = fallback.read_bytes()
    fallback.chmod(0o640)
    target = (os.path.relpath(stable / CODEX_ROLE, primary.parent) if legacy_target == "stable-relative"
              else str(old / CODEX_ROLE))
    primary.unlink()
    primary.symlink_to(target)
    rig.commit(CODEX_ROLE, 'name = "new-primary"\r\n', "new primary role")
    rig.commit(CODEX_FALLBACK, 'name = "new-fallback"\r\n', "new fallback role")
    assert run_update(rig, monkeypatch, *args, "--dry-run", env_override=env) == 0
    assert os.readlink(primary) == target and fallback.read_bytes() == old_fallback
    assert stable.resolve() == old
    capsys.readouterr()
    assert run_update(rig, monkeypatch, *args, env_override=env) == 0
    out = capsys.readouterr().out
    for role, rel in ((primary, CODEX_ROLE), (fallback, CODEX_FALLBACK)):
        with os.fdopen(os.open(role, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            assert stream.read() == (stable / rel).read_bytes() == (rig.clone / rel).read_bytes()
    command = next(line for line in out.splitlines() if line.startswith("откат выпуска: "))
    receipt = shlex.split(command.split(": ", 1)[1])[-1]
    assert run_update(rig, monkeypatch, "--rollback-release", receipt, env_override=env) == 0
    assert stable.resolve() == old and rig.link().resolve() == old / "bin/hw-run"
    assert os.readlink(primary) == target
    assert not fallback.is_symlink() and fallback.read_bytes() == old_fallback
    assert fallback.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("old_link", [False, True])
def test_failed_agy_publication_restores_exact_motor_and_settings(rig, monkeypatch, capsys, old_link):
    old = rig.make_release(rig.git(rig.clone, "rev-parse", "HEAD"))
    target = os.path.relpath(old / "bin/hw-run", rig.link().parent)
    stable = rig.releases / "hw-run-current"
    stable.symlink_to(old.name)
    if old_link:
        rig.link().symlink_to(target)
    commit_native_payload(rig)
    rig.commit("tools/claude-plugins/.claude-plugin/marketplace.json", "{}", "Claude fixture")
    plugins = rig.home / ".gemini/config/plugins"
    plugins.parent.mkdir(parents=True)
    foreign = rig.tmp / "foreign"
    foreign.mkdir()
    plugins.symlink_to(foreign, target_is_directory=True)  # refused at publication, after stable switch
    settings = rig.home / ".claude/settings.json"
    settings.parent.mkdir()
    before = b'{"extraKnownMarketplaces":{"hw-run-tools":{"source":{"path":"previous"}}}}\n'
    settings.write_bytes(before)
    settings.chmod(0o600)
    assert run_update(rig, monkeypatch, "--skip", "agents", "--skip", "bootstrap") == 1
    out = capsys.readouterr().out
    assert "FAIL plugins" in out and "небезопасный каталог" in out
    assert "откат выпуска:" not in out and "откат: ln" not in out and "откат: rm" not in out
    if old_link:
        assert os.readlink(rig.link()) == target
    else:
        assert not os.path.lexists(rig.link())
    assert os.readlink(stable) == old.name and os.readlink(plugins) == str(foreign)
    assert settings.read_bytes() == before and settings.stat().st_mode & 0o777 == 0o600
    assert not list(foreign.iterdir())


@pytest.mark.parametrize("foreign_motor", [False, True])
def test_early_native_cli_failure_rolls_back_only_our_motor(rig, monkeypatch, capsys, foreign_motor):
    old = rig.make_release(rig.git(rig.clone, "rev-parse", "HEAD"))
    target = os.path.relpath(old / "bin/hw-run", rig.link().parent)
    rig.link().symlink_to(target)
    commit_native_payload(rig)
    codex = rig.tmp / "private-codex"
    (codex / "sessions").mkdir(parents=True)
    fake_bin = rig.tmp / "fake-bin"
    fake_bin.mkdir()
    cli = fake_bin / "codex"
    foreign = rig.tmp / "foreign-motor"
    config = codex / "config.toml"
    script = "#!/bin/sh\n" + f"printf '# concurrent edit\\n' > {shlex.quote(str(config))}\n"
    if foreign_motor:
        script += f"ln -sfn {shlex.quote(str(foreign))} {shlex.quote(str(rig.link()))}\n"
    cli.write_text(script + "exit 42\n")
    cli.chmod(0o700)
    env = {"CODEX_HOME": str(codex), "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
           "HW_UPDATE_SKIP_CODEX_CLI": "0"}
    assert run_update(rig, monkeypatch, "--skip", "agents", "--skip", "bootstrap", env_override=env) == 1
    out = capsys.readouterr().out
    assert "Codex plugin marketplace add: код 42" in out
    assert "откат: ln" not in out
    assert ("откат выпуска:" in out) == foreign_motor
    assert ("изменена другим процессом" in out) == foreign_motor
    assert os.readlink(rig.link()) == (str(foreign) if foreign_motor else target)
    assert set(codex.iterdir()) == {codex / "sessions", config}
    assert config.read_bytes() == b"# concurrent edit\n"
    assert not (rig.releases / "hw-run-current").is_symlink()


def test_motor_preimage_is_not_replaced_if_changed_during_archive(rig, monkeypatch, capsys):
    old = rig.make_release(rig.git(rig.clone, "rev-parse", "HEAD"))
    rig.link().symlink_to(old / "bin/hw-run")
    stable = rig.releases / "hw-run-current"
    stable.symlink_to(old.name)
    (rig.home / ".gemini/antigravity-cli").mkdir(parents=True)
    commit_native_payload(rig)
    foreign = rig.tmp / "foreign-motor"
    fakebin = rig.tmp / "fakebin"
    fakebin.mkdir()
    shim = fakebin / "git"
    shim.write_text('#!/bin/sh\nif [ "$3" = archive ]; then ln -sfn '
                    + shlex.quote(str(foreign)) + " " + shlex.quote(str(rig.link())) + '; fi\nexec '
                    + shlex.quote(shutil.which("git")) + ' "$@"\n')
    shim.chmod(0o700)
    env = {"PATH": str(fakebin) + os.pathsep + os.environ["PATH"]}
    assert run_update(rig, monkeypatch, "--skip", "agents", "--skip", "bootstrap", env_override=env) == 1
    assert "FAIL hw-run" in capsys.readouterr().out
    assert os.readlink(rig.link()) == str(foreign) and os.readlink(stable) == old.name
    assert not (rig.home / ".gemini/config").exists()


def test_plugins_present_reports_ok(rig, monkeypatch, capsys):
    rig.commit("tools/claude-plugins/.claude-plugin/marketplace.json", "{}", "plugin fixture")
    rig.git(rig.clone, "push", "origin", "main")
    settings = rig.home / ".claude" / "settings.json"
    known = rig.home / ".claude" / "plugins" / "known_marketplaces.json"
    known.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"extraKnownMarketplaces": {"hw-run-tools": {"source": {"path": "/old"}}}}))
    known.write_text(json.dumps({"hw-run-tools": {"source": {"path": "/old"}}}))
    assert run_update(rig, monkeypatch) == 0
    assert "OK plugins" in capsys.readouterr().out
    release = rig.link().resolve().parent.parent
    expected = str(rig.releases / "hw-run-current" / "tools" / "claude-plugins")
    assert json.loads(settings.read_text())["extraKnownMarketplaces"]["hw-run-tools"]["source"]["path"] == expected
    assert json.loads(known.read_text())["hw-run-tools"]["source"]["path"] == expected
    current = rig.releases / "hw-run-current"  # ссылка на тот же релиз, что и bin/hw-run
    assert current.is_symlink()
    assert os.path.realpath(current) == str(release)


def test_local_ahead_refuses(rig, monkeypatch, capsys):
    rig.commit("local.md", "local", "local")
    assert run_update(rig, monkeypatch) == 1
    assert "локальные коммиты не в origin" in capsys.readouterr().out
    assert not rig.marker.exists()


def test_first_release_refuses_symlinked_release_parent_before_publication(rig, monkeypatch, capsys):
    alias = rig.tmp / "alias"
    alias.symlink_to(rig.releases, target_is_directory=True)
    env = {"HW_RUN_RELEASES": str(alias)}
    assert run_update(rig, monkeypatch, "--skip", "agents", "--skip", "bootstrap", env_override=env) == 1
    assert "FAIL hw-run: небезопасный каталог" in capsys.readouterr().out
    assert not os.path.lexists(rig.link()) and not list(rig.releases.iterdir())


def test_relative_releases_produce_absolute_link(rig, monkeypatch):
    relative = os.path.relpath(rig.releases, os.getcwd())
    assert run_update(rig, monkeypatch, env_override={"HW_RUN_RELEASES": relative}) == 0
    assert os.path.isabs(os.readlink(rig.link()))
    assert rig.link().resolve().is_file()


def test_empty_matching_release_is_rebuilt(rig, monkeypatch, capsys):
    head = rig.git(rig.clone, "rev-parse", "HEAD")
    release = rig.make_release(head, date=time.strftime('%Y%m%d'))
    (release / "bin" / "hw-run").unlink()
    rig.link().symlink_to(release / "bin" / "hw-run")
    assert run_update(rig, monkeypatch) == 0
    assert "OK hw-run" in capsys.readouterr().out
    assert rig.link().resolve().is_file()


def test_bootstrap_failure_redacts_secret(rig, monkeypatch, capsys):
    secret = "short-secret-value"
    rig.fake_bootstrap.write_text("echo TOKEN=" + secret + "\nexit 1\n")
    assert run_update(rig, monkeypatch) == 1
    out = capsys.readouterr().out
    assert "FAIL bootstrap" in out
    assert secret not in out


def test_insecure_release_parent_fails(rig, monkeypatch, capsys):
    rig.releases.chmod(0o777)
    assert run_update(rig, monkeypatch) == 1
    assert "FAIL hw-run" in capsys.readouterr().out
    assert not rig.link().exists()


def test_predictable_tmp_symlink_is_not_followed(rig, monkeypatch):
    head = rig.git(rig.clone, "rev-parse", "HEAD")
    victim = rig.tmp / "victim"
    victim.mkdir()
    fakebin = rig.tmp / "fakebin"
    fakebin.mkdir()
    shim = fakebin / "git"
    old_tmp = rig.releases / (f".hw-run-release-{head[:8]}-{time.strftime('%Y%m%d')}.tmp-")
    shim.write_text('#!/bin/sh\ncase " $* " in *" archive "*) ln -s ' + shlex.quote(str(victim)) + ' ' + shlex.quote(str(old_tmp)) + '$PPID;; esac\nexec ' + shlex.quote(shutil.which("git")) + ' "$@"\n')
    shim.chmod(0o755)
    assert run_update(rig, monkeypatch, env_override={"PATH": str(fakebin) + os.pathsep + os.environ["PATH"]}) == 0
    assert list(victim.iterdir()) == []


def test_archive_uses_pinned_sha(rig, monkeypatch):
    head = rig.git(rig.clone, "rev-parse", "HEAD")
    fakebin = rig.tmp / "fakebin"
    fakebin.mkdir()
    args_file = rig.tmp / "archive-args"
    shim = fakebin / "git"
    shim.write_text('#!/bin/sh\ncase " $* " in *" archive "*) printf "%s\\n" "$*" > ' + shlex.quote(str(args_file)) + ';; esac\nexec ' + shlex.quote(shutil.which("git")) + ' "$@"\n')
    shim.chmod(0o755)
    assert run_update(rig, monkeypatch, env_override={"PATH": str(fakebin) + os.pathsep + os.environ["PATH"]}) == 0
    assert args_file.read_text().strip().endswith("archive " + head)


@pytest.mark.parametrize("foreign_motor", [False, True])
def test_rollback_summary_command_restores_both_links_and_json(rig, monkeypatch, capsys, foreign_motor):
    """Команда из сводки возвращает обе ссылки и обе записи Claude."""
    old_release = rig.make_release("e" * 40)
    rig.link().symlink_to(old_release / "bin" / "hw-run")
    (rig.releases / "hw-run-current").symlink_to(old_release)
    rig.commit("tools/claude-plugins/.claude-plugin/marketplace.json", "{}", "plugin fixture")
    rig.git(rig.clone, "push", "origin", "main")
    settings = rig.home / ".claude" / "settings.json"
    known = rig.home / ".claude" / "plugins" / "known_marketplaces.json"
    known.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"extraKnownMarketplaces": {"hw-run-tools": {"source": {"path": "/old"}}}}))
    known.write_text(json.dumps({"hw-run-tools": {"source": {"path": "/old"}}}))
    head = rig.git(rig.clone, "rev-parse", "HEAD")
    new_release = rig.releases / f"hw-run-release-{head[:8]}-{time.strftime('%Y%m%d')}"
    assert run_update(rig, monkeypatch) == 0
    out = capsys.readouterr().out
    assert os.path.realpath(rig.link()) == str(new_release / "bin" / "hw-run")
    assert os.readlink(rig.releases / "hw-run-current") == str(new_release)
    line = next(line for line in out.splitlines() if line.startswith("откат выпуска: "))
    command = shlex.split(line.removeprefix("откат выпуска: "))
    assert command[2] == "--rollback-release"
    assert "откат: ln" not in out
    assert json.loads(settings.read_text())["extraKnownMarketplaces"]["hw-run-tools"]["source"]["path"] != "/old"
    if foreign_motor:
        rig.link().unlink()
        rig.link().write_text("foreign motor")
        installed = settings.read_bytes(), known.read_bytes()
        result = subprocess.run(command, env=rig.env(), capture_output=True, text=True)
        assert result.returncode == 1 and "изменена другим процессом" in result.stdout
        assert rig.link().read_text() == "foreign motor"
        assert os.readlink(rig.releases / "hw-run-current") == str(new_release)
        assert (settings.read_bytes(), known.read_bytes()) == installed
        rig.link().unlink()
        rig.link().symlink_to(new_release / "bin/hw-run")
    result = subprocess.run(command, env=rig.env(), capture_output=True, text=True)
    assert result.returncode == 0, result.stdout
    assert os.readlink(rig.link()) == str(old_release / "bin/hw-run")
    assert os.readlink(rig.releases / "hw-run-current") == str(old_release)
    assert json.loads(settings.read_text())["extraKnownMarketplaces"]["hw-run-tools"]["source"]["path"] == "/old"
    assert json.loads(known.read_text()) == {"hw-run-tools": {"source": {"path": "/old"}}}


def _release_log(rig):
    path = rig.tmp / "state" / "hw-update" / "releases.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_release_log_records_install_and_rollback_of_that_release(rig, monkeypatch, capsys):
    commit_native_payload(rig)
    (rig.home / ".codex" / "sessions").mkdir(parents=True)
    env = {"HW_UPDATE_SKIP_CODEX_CLI": "1"}
    args = ("--skip", "agents", "--skip", "bootstrap")
    assert run_update(rig, monkeypatch, *args, env_override=env) == 0
    rig.commit(CODEX_ROLE, 'name = "new-primary"\r\n', "new primary role")
    capsys.readouterr()
    assert run_update(rig, monkeypatch, *args, env_override=env) == 0
    out = capsys.readouterr().out
    installed = str((rig.releases / "hw-run-current").resolve())
    command = next(line for line in out.splitlines() if line.startswith("откат выпуска: "))
    receipt = shlex.split(command.split(": ", 1)[1])[-1]
    assert [row["kind"] for row in _release_log(rig)] == ["install", "install"]
    assert run_update(rig, monkeypatch, "--rollback-release", receipt, env_override=env) == 0
    rows = _release_log(rig)
    assert [row["kind"] for row in rows] == ["install", "install", "rollback"]
    assert os.path.realpath(rows[1]["release"]) == installed
    assert rows[2]["release"] == rows[1]["release"] != rows[0]["release"]
    assert all(row["at"].endswith("Z") for row in rows)
    # a repeated rollback of a restored receipt is not a second rollback
    assert run_update(rig, monkeypatch, "--rollback-release", receipt, env_override=env) == 0
    assert len(_release_log(rig)) == 3
    assert (rig.tmp / "state" / "hw-update" / "releases.jsonl").stat().st_mode & 0o777 == 0o600


def test_release_log_failure_only_warns(rig, monkeypatch, capsys):
    commit_native_payload(rig)
    (rig.home / ".codex" / "sessions").mkdir(parents=True)
    state = rig.tmp / "state" / "hw-update"
    state.mkdir(parents=True, mode=0o700)
    (state / "releases.jsonl").symlink_to(rig.tmp / "elsewhere.jsonl")
    env = {"HW_UPDATE_SKIP_CODEX_CLI": "1"}
    assert run_update(rig, monkeypatch, "--skip", "agents", "--skip", "bootstrap", env_override=env) == 0
    assert "WARN журнал выпусков не записан" in capsys.readouterr().out
    assert not (rig.tmp / "elsewhere.jsonl").exists()


def test_rollback_of_settings_only_receipt_is_not_a_release_rollback(rig, monkeypatch, tmp_path):
    receipts = tmp_path / "receipt"
    receipts.mkdir(mode=0o700)
    receipt = receipts / "rollback.json"
    receipt.write_text(json.dumps({"stable": [str(tmp_path / "no-link"), "", "release-a"],
                                   "stable_started": False, "links": [], "roles": [], "json": [],
                                   "dirs": [], "motor": None, "codex": None}))
    receipt.chmod(0o600)
    assert run_update(rig, monkeypatch, "--rollback-release", receipt) == 0
    assert json.loads(receipt.read_text()) == {"restored": True}
    assert _release_log(rig) == []


def test_release_log_fifo_does_not_hang_and_mode_is_tightened(rig, monkeypatch, capsys):
    import signal
    commit_native_payload(rig)
    (rig.home / ".codex" / "sessions").mkdir(parents=True)
    state = rig.tmp / "state" / "hw-update"
    state.mkdir(parents=True, mode=0o700)
    log = state / "releases.jsonl"
    os.mkfifo(log, 0o600)

    def hang(*_):
        raise TimeoutError("journal write blocked")

    old = signal.signal(signal.SIGALRM, hang)
    signal.alarm(30)
    try:
        assert run_update(rig, monkeypatch, "--skip", "agents", "--skip", "bootstrap",
                          env_override={"HW_UPDATE_SKIP_CODEX_CLI": "1"}) == 0
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert "WARN журнал выпусков не записан" in capsys.readouterr().out
    log.unlink()
    log.write_text("")
    log.chmod(0o644)
    rig.commit(CODEX_ROLE, 'name = "next"\r\n', "next role")
    assert run_update(rig, monkeypatch, "--skip", "agents", "--skip", "bootstrap",
                      env_override={"HW_UPDATE_SKIP_CODEX_CLI": "1"}) == 0
    assert log.stat().st_mode & 0o777 == 0o600 and [r["kind"] for r in _release_log(rig)] == ["install"]
