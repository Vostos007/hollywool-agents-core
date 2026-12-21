import hashlib
import json
import os
import shutil
import shlex
import sys
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]  # <repo>/install/tests/... -> корень репозитория
BOOTSTRAP = REPO / "install" / "bootstrap.sh"


def make_checkout(root: Path, canon="# CANON (1c-canonical-kernel-sentinel)\n"):
    (root / "install").mkdir(parents=True)
    (root / "CANON.md").write_text(canon)
    (root / "hooks").mkdir()
    (root / "skills" / "own").mkdir(parents=True)
    (root / "skills" / "vendor").mkdir(parents=True)
    (root / "orchestration").mkdir()
    (root / ".git").mkdir()
    (root / "bin").mkdir()
    for name in ("hw-update", "hw-run", "hw-home"):
        (root / "bin" / name).write_text("#!/bin/sh\n")
    shutil.copy2(REPO / "orchestration" / "agents_home.py", root / "orchestration" / "agents_home.py")
    shutil.copy2(BOOTSTRAP, root / "install" / "bootstrap.sh")
    for name in ("sync", "check", "instructions.py"):  # настоящие входы из репозитория
        shutil.copy2(REPO / "install" / name, root / "install" / name)
    for name in ("sync", "check"):
        (root / "install" / name).chmod(0o755)


def make_checkout_with_bin(root: Path) -> Path:
    """Чекаут с входами bin/hw-ops и bin/hw-permit: они в MAP bootstrap (29.10)."""
    make_checkout(root)
    for name in ("hw-ops", "hw-permit"):
        (root / "bin" / name).write_text("#!/bin/sh\n", encoding="utf-8")
    return root


def run_bootstrap(root: Path, home: Path, *args, **env_extra):
    base = {k: v for k, v in os.environ.items() if k != "CODEX_HOME"}  # P1 (Opus): не пробивать tmp
    env = {**base, "AGENTS_HOME": str(root), "HOME": str(home), **env_extra}
    return subprocess.run(["/bin/bash", str(BOOTSTRAP), "--root", str(root), "--home", str(home), *args],
                          capture_output=True, text=True, env=env)


def snapshot_tree(root: Path):
    # Sol-P1 (перепроверка 6): каталоги и симлинки тоже - пустой созданный каталог есть утечка
    return tuple(
        (str(path.relative_to(root)),
         os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else "dir")
        for path in sorted(root.rglob("*"))
        if "__pycache__" not in path.parts  # байткод интерпретатора - не след bootstrap
    )


def snapshot_bootstrap(root: Path, home: Path):
    links = tuple(
        (str(path.relative_to(home)), os.readlink(path) if path.is_symlink() else None)
        for path in (home / ".claude" / "hooks", home / ".claude" / "skills" / "own",
                     home / ".claude" / "skills" / "vendor")
    )
    return {
        "links": links,
        "targets": snapshot_tree(home),
        "state": read_optional(root / ".contour-state.json"),
        "interchange": read_optional(root / ".contour-instructions.json"),
        "codex": read_optional(home / ".codex" / "AGENTS.md"),  # P1 (Opus): цель codex под codex_root(home)
        "root": snapshot_tree(root),  # Sol-P1 (перепроверка 6): lock-файл, отчёты, journal - всё дерево канона
    }


def read_optional(path: Path):
    return path.read_bytes() if path.exists() else None


def fail_after_success(root: Path, command: str):
    original = root / "install" / command
    real = original.with_name(f"{command}.real")
    original.rename(real)
    if command == "sync":
        body = f'''#!/bin/bash
if [ "$1" = "--restore" ]; then
  exec "{real}" "$@"
fi
"{real}" "$@"
status=$?
[ "$status" -ne 0 ] && exit "$status"
exit 1
'''
    else:
        body = f'''#!/bin/bash
"{real}" "$@"
status=$?
[ "$status" -ne 0 ] && exit "$status"
exit 1
'''
    original.write_text(body)
    original.chmod(0o755)


def test_bootstrap_links_dangerous_guard_and_patterns(tmp_path):
    root = tmp_path / "agents"
    home = tmp_path / "home"
    make_checkout(root)
    for name in ("deny-dangerous.sh", "dangerous-patterns.txt"):
        (root / "hooks" / name).write_text("fixture\n")
    result = run_bootstrap(root, home, BOOTSTRAP_ONLY="hooks/deny-dangerous.sh,hooks/dangerous-patterns.txt", BOOTSTRAP_LINKS_ONLY="1")
    assert result.returncode == 0, result.stderr
    for name in ("deny-dangerous.sh", "dangerous-patterns.txt"):
        assert (home / ".agents" / "hooks" / name).resolve() == root / "hooks" / name


def test_bootstrap_links_skills_but_not_claude_hooks(tmp_path):
    root = tmp_path / "agents"
    home = tmp_path / "home"
    make_checkout(root)
    (home / ".claude").mkdir(parents=True)
    (home / ".zcode").mkdir(parents=True)
    r = run_bootstrap(root, home)
    assert r.returncode == 0, r.stderr
    assert not (home / ".claude" / "hooks").exists()  # записи hooks:$HOME/.claude/hooks в карте нет (#680)
    assert (home / ".claude" / "skills" / "own").is_symlink()
    assert (home / ".claude" / "skills" / "vendor").is_symlink()
    assert (home / ".zcode" / "AGENTS.md").exists()  # sync отработал после карты


def test_bootstrap_links_config_home_refuses_real_dir_and_adopts(tmp_path):
    """Наряд jev-one-source: запись «.» карты — ссылка ~/.config/hollywool-agents/home
    на этот чекаут; чужой каталог — REFUSE, чужая ссылка — ADOPT_LINKS=1."""
    root = tmp_path / "agents"
    other = tmp_path / "other-agents"
    home = tmp_path / "home"
    make_checkout(root)
    make_checkout(other)
    (home / ".claude").mkdir(parents=True)
    link = home / ".config" / "hollywool-agents" / "home"

    r = run_bootstrap(root, home)
    assert r.returncode == 0, r.stderr
    assert link.is_symlink() and os.readlink(link) == str(root)

    link.unlink()
    link.mkdir(parents=True)  # чужой реальный каталог
    r2 = run_bootstrap(root, home)
    assert r2.returncode == 1 and "REFUSE" in r2.stderr
    assert link.is_dir() and not link.is_symlink()

    link.rmdir()
    link.symlink_to(other)  # чужая ссылка на другой чекаут
    r3 = run_bootstrap(root, home)
    assert r3.returncode == 1 and "REFUSE" in r3.stderr
    assert os.readlink(link) == str(other)
    assert run_bootstrap(root, home, ADOPT_LINKS="1").returncode == 0
    assert os.readlink(link) == str(root)

    vendor = home / ".claude" / "skills" / "vendor"
    vendor.unlink()
    vendor.symlink_to(other / "skills" / "vendor")  # чужая ссылка — не наш чекаут
    r4 = run_bootstrap(root, home)
    assert r4.returncode == 1 and "чужой путь" in r4.stderr
    assert os.readlink(vendor) == str(other / "skills" / "vendor")  # не тронута
    r5 = run_bootstrap(root, home, ADOPT_LINKS="1")
    assert r5.returncode == 0, r5.stderr
    assert os.readlink(vendor) == str(root / "skills" / "vendor")


def test_bootstrap_refuses_real_dir(tmp_path):
    root = tmp_path / "agents"
    home = tmp_path / "home"
    make_checkout(root)
    vendor = home / ".claude" / "skills" / "vendor"
    vendor.mkdir(parents=True)
    (vendor / "чужой-хук.sh").write_text("# чужое содержимое\n")
    r = run_bootstrap(root, home)
    assert r.returncode == 1
    assert "REFUSE" in r.stderr and (vendor / "чужой-хук.sh").exists()
    assert not (home / ".zcode").exists()  # sync/check не запускались


def test_bootstrap_ignores_foreign_claude_hooks_dir(tmp_path):
    """#680 п.7: записи hooks:$HOME/.claude/hooks в карте нет: чужой обычный
    каталог с живыми хуками не отказывает bootstrap и не трогается."""
    root = tmp_path / "agents"
    home = tmp_path / "home"
    make_checkout(root)
    hooks = home / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "живой-хук.py").write_text("# чужой живой хук\n")
    (home / ".zcode").mkdir(parents=True)  # sync создаёт .zcode только поверх существующего каталога
    r = run_bootstrap(root, home)
    assert r.returncode == 0, r.stderr
    assert (hooks / "живой-хук.py").exists()  # файл на месте
    assert hooks.is_dir() and not hooks.is_symlink()  # каталог не стал ссылкой
    assert (home / ".claude" / "skills" / "own").is_symlink()  # остальные записи применены
    assert (home / ".zcode" / "AGENTS.md").exists()  # sync отработал


def test_bootstrap_conflict_on_last_entry_zero_changes(tmp_path):
    """P1 круга 4: конфликт на поздней записи не оставляет ранних изменений (двухфазность)."""
    root = tmp_path / "agents"
    home = tmp_path / "home"
    make_checkout(root)
    (home / ".claude").mkdir(parents=True)
    own = home / ".claude" / "skills" / "own"
    own.parent.mkdir(parents=True, exist_ok=True)
    vendor = home / ".claude" / "skills" / "vendor"
    vendor.mkdir(parents=True)
    (vendor / "чужое").write_text("не наше\n")  # конфликт на ПОСЛЕДНЕЙ записи карты
    r = run_bootstrap(root, home)
    assert r.returncode == 1
    assert not (home / ".claude" / "hooks").exists()  # записи hooks в карте нет - ссылка не создаётся
    assert not own.exists()
    assert (vendor / "чужое").exists()


def test_bootstrap_rolls_back_links_when_sync_fails(tmp_path):
    """Sol-P1 (attempt 7): отказ sync ПОСЛЕ применения карты откатывает ссылки."""
    root = tmp_path / "agents"
    home = tmp_path / "home"
    make_checkout(root, canon="# CANON\n")
    (home / ".claude").mkdir(parents=True)
    # sync гарантированно падает: CANON.md удаляем после make_checkout.
    (root / "CANON.md").unlink()
    r = run_bootstrap(root, home)
    assert r.returncode == 1
    assert "sync отказал" in r.stderr
    assert not (home / ".claude" / "hooks").exists()  # записи hooks в карте нет - ссылка не создаётся
    assert not (home / ".claude" / "skills" / "own").exists()


def test_repoint_rollback_preserves_foreign_replacement(tmp_path):
    root = tmp_path / "agents"
    home = tmp_path / "home"
    make_checkout(root)
    dst = home / ".claude/skills/vendor"
    dst.parent.mkdir(parents=True)
    dst.symlink_to(tmp_path / "old")
    sync = root / "install/sync"
    sync.write_text(f'#!/bin/bash\nrm -f "{dst}"\nln -s "{tmp_path / "foreign"}" "{dst}"\nexit 1\n')
    sync.chmod(0o755)
    result = run_bootstrap(root, home, ADOPT_LINKS="1", BOOTSTRAP_ONLY="skills/vendor")
    assert result.returncode == 1
    assert os.readlink(dst) == str(tmp_path / "foreign")
    assert "ROLLBACK:" in result.stderr and "изменён" in result.stderr


def test_bootstrap_rolls_back_late_link_failure(tmp_path):
    """Sol-P1 (attempt 7): сбой ПОСЛЕДНЕЙ ссылки карты оставляет ноль изменений."""
    import stat

    root = tmp_path / "agents"
    home = tmp_path / "home"
    make_checkout(root)
    (home / ".claude").mkdir(parents=True)
    # делаем родителя целей bin/* недоступным для mkdir/ln: файл на месте каталога .local
    (home / ".local").write_text("файл на месте каталога\n")
    r = run_bootstrap(root, home)
    assert r.returncode == 1
    assert not (home / ".claude" / "skills" / "own").exists()  # ранняя ссылка откачена
    assert not (home / ".claude" / "hooks").exists()  # записи hooks в карте нет - ссылка не создаётся


def test_bootstrap_foreign_symlink_refuses_and_adopt_repoints(tmp_path):
    """P1 круга 4: чужой симлинк - REFUSE; перепривязка только с ADOPT_LINKS=1 и журналом."""
    root = tmp_path / "agents"
    other = tmp_path / "other-agents"
    home = tmp_path / "home"
    make_checkout(root)
    make_checkout(other)
    (home / ".claude" / "skills").mkdir(parents=True)
    dst = home / ".claude" / "skills" / "vendor"
    dst.symlink_to(other / "skills" / "vendor")
    r = run_bootstrap(root, home)
    assert r.returncode == 1 and "чужой путь" in r.stderr
    assert os.readlink(dst) == str(other / "skills" / "vendor")  # не тронута
    r2 = run_bootstrap(root, home, ADOPT_LINKS="1")
    assert r2.returncode == 0, r2.stderr
    assert os.readlink(dst) == str(root / "skills" / "vendor")
    log = (root / ".bootstrap-repoint.log").read_text()
    assert str(other / "skills" / "vendor") in log  # прежняя цель записана
    r3 = run_bootstrap(root, home)
    assert r3.returncode == 0 and "OK (уже)" in r3.stdout  # идемпотентность


def test_sync_failure_restores_links_targets_and_metadata(tmp_path):
    root = tmp_path / "agents"
    home = tmp_path / "home"
    make_checkout(root)
    (home / ".claude").mkdir(parents=True)
    fail_after_success(root, "sync")
    before = snapshot_bootstrap(root, home)  # снимок после подмены fixture: считается только след bootstrap
    failed = run_bootstrap(root, home)
    assert failed.returncode == 1
    assert "sync отказал" in failed.stderr
    assert snapshot_bootstrap(root, home) == before


def test_check_failure_restores_links_targets_and_metadata(tmp_path):
    root = tmp_path / "agents"
    home = tmp_path / "home"
    make_checkout(root)
    (home / ".claude").mkdir(parents=True)
    fail_after_success(root, "check")
    before = snapshot_bootstrap(root, home)  # снимок после подмены fixture: считается только след bootstrap
    failed = run_bootstrap(root, home)
    assert failed.returncode == 1
    assert "check отказал" in failed.stderr
    assert snapshot_bootstrap(root, home) == before


def make_native_opencode(tmp_path):
    root, home = tmp_path / "agents", tmp_path / "home"
    make_checkout(root, canon=(REPO / "CANON.md").read_text())
    truthsource = tmp_path / "truthsource"
    links = {}
    for harness, folder, name in (("claude", ".claude", "CLAUDE.md"), ("codex", ".codex", "AGENTS.md"),
                                  ("opencode", ".config/opencode", "AGENTS.md")):
        source = truthsource / "adapters" / harness / name
        source.parent.mkdir(parents=True)
        source.write_text(f"# TruthSource {harness} policy\n")
        link = home / folder / name
        link.parent.mkdir(parents=True)
        link.symlink_to(os.path.relpath(source, link.parent))
        links[str(link)] = str(source)
    connection = home / ".truthsource/connection.json"
    connection.parent.mkdir()
    connection.write_text(json.dumps({"repository": str(truthsource), "links": links}))
    (link.parent / "opencode.jsonc").write_text(
        '{ // "instructions": ["not active"]\n "model": "https://example.invalid/m", "instructions": [],\n}\n')
    return root, home, link, source, connection


def run_instruction_command(root, home, command, *args, **env_extra):
    env = {**os.environ, "HOME": str(home), **env_extra}
    env.pop("CODEX_HOME", None)
    return subprocess.run([str(root / "install" / command), "--root", str(root), "--home", str(home), *args],
                          capture_output=True, text=True, env=env)


def test_native_opencode_sync_check_and_bootstrap_preserve_shared_files(tmp_path):
    root, home, link, source, _ = make_native_opencode(tmp_path)
    before = snapshot_bootstrap(root, home)
    dry = run_instruction_command(root, home, "sync", "--harness", "opencode", "--dry-run")
    assert dry.returncode == 0, dry.stdout + dry.stderr
    row, = json.loads(dry.stdout)["synced"]
    assert row["target"] == str(link) and row["dry_run"] is True
    assert snapshot_bootstrap(root, home) == before

    sync = run_instruction_command(root, home, "sync", "--harness", "opencode")
    assert sync.returncode == 0, sync.stdout + sync.stderr
    row, = json.loads(sync.stdout)["synced"]
    assert row["target"] == str(link) and row["kind"] == "native" and row["verified"] is False
    state = json.loads((root / ".contour-state.json").read_text())
    assert state["last_generated"] == {}  # read-only recognition does not own either file
    assert snapshot_tree(home) == before["targets"]

    check = run_instruction_command(root, home, "check", "--allow-unverified")
    assert check.returncode == 0, check.stdout + check.stderr
    report = json.loads(check.stdout)
    row = next(t for t in report["targets"] if t["harness"] == "opencode")
    assert row["target"] == str(link) and row["status"] == "unverified"
    assert report["targets_ok"] and not report["coverage_complete"]
    assert report["golden"]["opencode"]["once"]
    assert run_instruction_command(root, home, "check").returncode == 1

    # The MCP installer selects its default clients, independently of --harness and native instructions.
    (root / "install/install_mcp_base.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "assert sys.argv[1:] == ['--apply'], sys.argv[1:]\n"
        "p = Path.home() / '.config/opencode/opencode.json'\n"
        "cfg = json.loads(p.read_text())\n"
        "cfg['mcp'] = {'serena': {}, 'graphify': {}, 'gbrain': {}}\n"
        "p.write_text(json.dumps(cfg))\n"
        "print('MCP fixture applied')\n")
    config = link.with_name("opencode.json")
    config.write_text('{"instructions": [], "model": "fixture"}')
    configc = config.with_suffix(".jsonc")
    before_configc = configc.read_bytes()
    for args in ((), ("--harness", "claude,codex")):
        boot = run_bootstrap(root, home, *args)
        assert boot.returncode == 0 and "MCP fixture applied" in boot.stdout, boot.stdout + boot.stderr
        assert json.loads(config.read_text()) == {
            "instructions": [], "model": "fixture", "mcp": {"serena": {}, "graphify": {}, "gbrain": {}},
        }, boot.stdout + boot.stderr
        assert configc.read_bytes() == before_configc
        assert link.resolve() == source and link.read_bytes() == b"# TruthSource opencode policy\n"
        assert run_instruction_command(root, home, "check", "--allow-unverified").returncode == 0


@pytest.mark.parametrize("local_agents", [False, True])
def test_pointer_without_native_registration_keeps_unverified_check(tmp_path, local_agents):
    root, home, link, _, connection = make_native_opencode(tmp_path)
    registration = json.loads(connection.read_text())
    del registration["links"][str(link)]
    connection.write_text(json.dumps(registration))
    link.unlink()
    if local_agents:
        link.write_text("# Ручные инструкции\n")
        link.with_name("opencode.json").write_text('{"instructions": null}')
    before = snapshot_tree(link.parent)
    check = run_instruction_command(root, home, "check", "--allow-unverified")
    assert check.returncode == 0, check.stdout + check.stderr
    report = json.loads(check.stdout)
    row = next(t for t in report["targets"] if t["harness"] == "opencode")
    assert row["status"] == "unverified" and row.get("kind") != "native"
    assert report["targets_ok"] and not report["coverage_complete"]
    assert run_instruction_command(root, home, "check").returncode == 1
    assert run_instruction_command(root, home, "sync", "--harness", "opencode").returncode == 1
    boot = run_bootstrap(root, home, "--harness", "claude,codex")
    assert boot.returncode == 0, boot.stdout + boot.stderr
    assert snapshot_tree(link.parent) == before


@pytest.mark.parametrize("flag", ["--probe-rollback", "--restore"])
def test_legacy_opencode_rollback_after_switching_to_pointer(tmp_path, flag):
    root, home = tmp_path / "agents", tmp_path / "home"
    make_checkout(root)
    config = home / ".config/opencode/opencode.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"model": "fixture"}\n')
    agents = config.with_name("AGENTS.md")
    agents.write_text("# Ручные инструкции\n")
    original = agents.read_bytes()
    trial = run_instruction_command(root, home, "sync", "--probe", "--harness", "opencode")
    assert trial.returncode == 0, trial.stdout + trial.stderr
    data = json.loads(config.read_text())
    assert data["instructions"] == [str(root / "CANON.md")] and agents.read_bytes() != original
    (root / "CANON.md").write_bytes((REPO / "CANON.md").read_bytes())
    if flag == "--restore":
        data["mcp"] = {"serena": {}}
        config.write_text(json.dumps(data))
    before = snapshot_bootstrap(root, home)
    boot = run_bootstrap(root, home)
    assert boot.returncode == 1 and "sync отказал" in boot.stderr
    assert snapshot_bootstrap(root, home) == before  # bootstrap did not write or restore the legacy probe
    restored = run_instruction_command(root, home, "sync", flag, "--harness", "opencode")
    assert restored.returncode == 0, restored.stdout + restored.stderr
    del data["instructions"]
    assert json.loads(config.read_text()) == data
    assert agents.read_bytes() == original
    assert json.loads((root / ".contour-state.json").read_text())["last_generated"] == {}


@pytest.mark.parametrize("problem", ["missing", "unmanaged", "foreign", "unregistered-symlink",
                                     "registered-wrong-adapter", "dangling", "bad-connection", "bad-jsonc",
                                     "bad-jsonc-comma", "duplicate-key", "wrong-type", "competing",
                                     "legacy-competing", "dangling-config", "override"])
def test_native_opencode_refuses_without_modifying_policy_or_config(tmp_path, problem):
    root, home, link, source, connection = make_native_opencode(tmp_path)
    config = link.parent / "opencode.jsonc"
    env = {}
    if problem in ("missing", "unmanaged", "foreign", "unregistered-symlink", "registered-wrong-adapter", "dangling"):
        link.unlink()
        if problem == "unmanaged":
            link.write_bytes(source.read_bytes())
        elif problem in ("foreign", "unregistered-symlink", "registered-wrong-adapter"):
            foreign = source.parents[1] / "other/AGENTS.md"
            foreign.parent.mkdir()
            foreign.write_bytes(source.read_bytes())
            link.symlink_to(foreign)
            record = json.loads(connection.read_text())
            if problem == "registered-wrong-adapter":
                record["links"][str(link)] = str(foreign)
                connection.write_text(json.dumps(record))
            elif problem == "unregistered-symlink":
                del record["links"][str(link)]
                connection.write_text(json.dumps(record))
        elif problem == "dangling":
            link.symlink_to(source)
            source.unlink()
    elif problem == "bad-connection":
        connection.write_text('{"links": []}')
    elif problem == "legacy-competing":
        (config.parent / "config.json").write_text('{"instructions": ["extra.md"]}')
    elif problem == "dangling-config":
        config.unlink()
        config.symlink_to(config.with_name("missing.jsonc"))
    elif problem == "override":
        env["OPENCODE_CONFIG_CONTENT"] = '{"instructions": ["fixture-not-logged.md"]}'
    else:
        config.write_text({"bad-jsonc": "{ /* unterminated", "bad-jsonc-comma": "{,}",
                           "duplicate-key": '{"instructions": ["extra.md"], "instructions": []}',
                           "wrong-type": '{"instructions": null}',
                           "competing": '{"instruct\\u0069ons": ["extra.md"]}'}[problem])
    before = snapshot_bootstrap(root, home)
    for args in ((), ("--dry-run",), ("--adopt", "--dry-run")):
        sync = run_instruction_command(root, home, "sync", "--harness", "opencode", *args, **env)
        assert sync.returncode == 1, sync.stdout + sync.stderr
        refusal, = json.loads(sync.stdout)["refused"]
        assert refusal["harness"] == "opencode" and "механизм не подтверждён" not in refusal["reason"]
        assert "fixture-not-logged.md" not in sync.stdout + sync.stderr
        assert snapshot_bootstrap(root, home) == before
    boot = run_bootstrap(root, home, ADOPT_LINKS="1", **env)
    assert boot.returncode == 1 and "sync отказал" in boot.stderr
    assert snapshot_bootstrap(root, home) == before
    check = run_instruction_command(root, home, "check", "--allow-unverified", **env)
    assert check.returncode == 1, check.stdout + check.stderr
    report = json.loads(check.stdout)
    assert not report["targets_ok"] and not report["golden_ok"] and not report["golden"]["opencode"]["once"]
    assert snapshot_tree(home) == before["targets"]


@pytest.mark.parametrize("failure", ["sync", "check"])
def test_native_opencode_rollback_leaves_shared_files_and_old_records_untouched(tmp_path, failure):
    root, home, link, source, _ = make_native_opencode(tmp_path)
    config = link.parent / "opencode.json"
    config.write_text('{"instructions": [], "model": "m"}\n')
    state = {"last_generated": {
        str(config): {"sha": hashlib.sha256(b"[]").hexdigest(), "created": True},
        str(link): {"sha": hashlib.sha256(source.read_bytes()).hexdigest(), "created": True},
    }}
    (root / ".contour-state.json").write_text(json.dumps(state))
    fail_after_success(root, failure)
    before = snapshot_bootstrap(root, home)
    for flag, reason in (("--probe", "TruthSource"), ("--probe-rollback", "симлинк"), ("--restore", "симлинк")):
        result = run_instruction_command(root, home, "sync", "--harness", "opencode", flag)
        assert result.returncode == 1 and reason in result.stdout, result.stdout + result.stderr
        assert snapshot_bootstrap(root, home) == before
    boot = run_bootstrap(root, home)
    assert boot.returncode == 1 and f"{failure} отказал" in boot.stderr, boot.stdout + boot.stderr
    assert "restore failed" not in boot.stderr
    assert snapshot_bootstrap(root, home) == before


# --- наряд 29.10: hw-ops/hw-permit в MAP, перепривязка только по ADOPT_LINKS=1 ----

def test_bootstrap_installs_hw_home_and_printed_rollback_works(tmp_path):
    a = make_checkout_with_bin(tmp_path / "agents-a")
    b = make_checkout_with_bin(tmp_path / "agents-b")
    home = tmp_path / "home"
    for root in (a, b):
        shutil.copy2(REPO / "bin" / "hw-home", root / "bin" / "hw-home")
        shutil.copy2(REPO / "bin" / "hw-update", root / "bin" / "hw-update")
        shutil.copy2(REPO / "orchestration" / "agents_home.py", root / "orchestration" / "agents_home.py")
    result = run_bootstrap(a, home)
    assert result.returncode == 0, result.stderr
    installed = home / ".local" / "bin" / "hw-home"
    assert installed.is_file()
    env = {**os.environ, "HOME": str(home), "PATH": f"{installed.parent}:/usr/bin:/bin"}
    result = subprocess.run([sys.executable, str(a / "orchestration" / "agents_home.py"), "set", str(b)],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    rollback = next(line.removeprefix("откат: ") for line in result.stdout.splitlines()
                    if line.startswith("откат: hw-home set"))
    undo = subprocess.run(shlex.split(rollback), env=env, capture_output=True, text=True)
    assert undo.returncode == 0, undo.stderr
    assert (home / ".config" / "hollywool-agents" / "home").resolve() == a


def test_bootstrap_installs_hw_ops_and_hw_permit_from_map(tmp_path):
    root = make_checkout_with_bin(tmp_path / "agents")
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    result = run_bootstrap(root, home)
    assert result.returncode == 0, result.stderr
    assert os.readlink(home / ".local" / "bin" / "hw-ops") == str(root / "bin" / "hw-ops")
    assert os.readlink(home / ".local" / "bin" / "hw-permit") == str(root / "bin" / "hw-permit")
    assert os.readlink(home / ".config" / "hollywool-agents" / "home") == str(root)


def test_bootstrap_refuses_foreign_link_without_adopt(tmp_path):
    root = make_checkout_with_bin(tmp_path / "agents")
    old = make_checkout_with_bin(tmp_path / "agents-old")
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    r1 = run_bootstrap(root, home)
    assert r1.returncode == 0, r1.stderr
    foreign = tmp_path / "совсем-чужое"
    (foreign / "skills" / "vendor").mkdir(parents=True)
    vendor = home / ".claude" / "skills" / "vendor"
    vendor.unlink()
    vendor.symlink_to(foreign / "skills" / "vendor")  # чужая цель — не наш чекаут
    marker = home / ".config" / "hollywool-agents" / "home"
    marker.unlink()
    marker.symlink_to(old)
    r2 = run_bootstrap(root, home)
    assert r2.returncode == 1 and "чужой путь" in r2.stderr
    assert os.readlink(vendor) == str(foreign / "skills" / "vendor")  # не тронута
    assert os.readlink(marker) == str(old)  # ноль изменений: двухфазность


# --- круг prev-rev, находка 3: чужие ссылки — REFUSE, ноль изменений -----------


def test_bootstrap_refuses_symlink_to_foreign_skills_vendor(tmp_path):
    root = make_checkout_with_bin(tmp_path / "agents")
    old = make_checkout_with_bin(tmp_path / "old")
    foreign = tmp_path / "foreign"
    (foreign / "skills" / "vendor").mkdir(parents=True)
    (old / "skills" / "vendor").rmdir()
    (old / "skills" / "vendor").symlink_to(foreign / "skills" / "vendor")
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    assert run_bootstrap(root, home).returncode == 0
    marker = home / ".config" / "hollywool-agents" / "home"
    marker.unlink()
    marker.symlink_to(old)
    vendor = home / ".claude" / "skills" / "vendor"
    vendor.unlink()
    vendor.symlink_to(foreign / "skills" / "vendor")
    result = run_bootstrap(root, home)
    assert result.returncode == 1 and "REFUSE" in result.stderr
    assert os.readlink(vendor) == str(foreign / "skills" / "vendor")


def test_bootstrap_refuses_dotdot_escape_target(tmp_path):
    """Цель с .. наружу нашего чекаута — чужой путь: REFUSE, ноль изменений."""
    root = make_checkout_with_bin(tmp_path / "agents")
    old = make_checkout_with_bin(tmp_path / "agents-old")
    make_checkout(tmp_path / "foreign")
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    assert run_bootstrap(root, home).returncode == 0
    marker = home / ".config" / "hollywool-agents" / "home"
    marker.unlink()
    marker.symlink_to(old)
    escape = old / "bin" / ".." / ".." / "foreign" / "bin" / "hw-ops"
    ops = home / ".local" / "bin" / "hw-ops"
    ops.unlink()
    ops.symlink_to(escape)
    r2 = run_bootstrap(root, home)
    assert r2.returncode == 1 and "чужой путь" in r2.stderr
    assert os.readlink(ops) == str(escape)  # не тронута
    assert os.readlink(marker) == str(old)  # ноль изменений


def test_bootstrap_refuses_wrong_file_inside_old_checkout(tmp_path):
    """Цель — файл чужого (не нашего) чекаута, не тот, что в записи MAP: REFUSE."""
    root = make_checkout_with_bin(tmp_path / "agents")
    old = make_checkout_with_bin(tmp_path / "agents-old")
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    assert run_bootstrap(root, home).returncode == 0
    marker = home / ".config" / "hollywool-agents" / "home"
    marker.unlink()
    marker.symlink_to(old)
    wrong = old / "bin" / "hw-permit"  # запись MAP — hw-ops, цель другая
    ops = home / ".local" / "bin" / "hw-ops"
    ops.unlink()
    ops.symlink_to(wrong)
    r2 = run_bootstrap(root, home)
    assert r2.returncode == 1 and "чужой путь" in r2.stderr
    assert os.readlink(ops) == str(wrong)  # не тронута
    assert os.readlink(marker) == str(old)  # ноль изменений


def test_bootstrap_stderr_has_no_realpath_noise(tmp_path):
    """Ревью #441 круг 5: отказ realpath -e и есть «не готово»; его текст
    «No such file or directory» в stderr не нужен - ни при первой установке
    на пустом HOME, ни перед REFUSE висячей ссылки."""
    root = tmp_path / "agents"
    home = tmp_path / "home"
    make_checkout(root)
    (home / ".claude").mkdir(parents=True)
    (home / ".zcode").mkdir(parents=True)
    r = run_bootstrap(root, home)
    assert r.returncode == 0, r.stderr
    noise = [l for l in r.stderr.splitlines() if l.startswith("realpath:")]
    assert not noise, r.stderr
    old = tmp_path / "agents-old"
    make_checkout(old)
    marker = home / ".config" / "hollywool-agents" / "home"
    marker.unlink()
    marker.symlink_to(old / "nonexistent")  # висячая ссылка
    r2 = run_bootstrap(root, home)
    assert r2.returncode == 1 and "REFUSE" in r2.stderr, r2.stderr
    noise2 = [l for l in r2.stderr.splitlines() if l.startswith("realpath:")]
    assert not noise2, r2.stderr
