"""Unit tests for dual-repo --private-only selection in .github/checks/run_fast_tests.py."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_rft():
    spec = importlib.util.spec_from_file_location(
        "run_fast_tests_dual", ROOT / ".github/checks/run_fast_tests.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_git_tree(tmp_path: Path, *, conf_text: str | None = None, extra_files: dict[str, str] | None = None):
    files = {
        "tests/test_priv_smoke.py": "def test_ok(): pass\n",
        "tests/test_priv_affected.py": "def test_ok(): pass\n",
        "tests/test_open_exported.py": "def test_ok(): pass\n",
        "tests/test_open_excluded.py": "def test_ok(): pass\n",
        "tools/mod.py": "X = 1\n",
    }
    if extra_files:
        files.update(extra_files)
    if conf_text is not None:
        files[".github/repo-split.conf"] = conf_text
    for rel, body in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body.encode("utf-8"))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=tmp_path, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()


DEFAULT_CONF = (
    "PUBLIC_REPO=example/core\n"
    "SCHEME=snapshot\n"
    "PREFIX=.\n"
    "INCLUDE=tests/test_open_exported.py\n"
    "INCLUDE=tests/test_open_excluded.py\n"
    "INCLUDE=tools/mod.py\n"
    "EXCLUDE=tests/test_open_excluded.py\n"
)


def test_private_only_excludes_exported_public_tests_and_keeps_excluded_and_private(tmp_path, monkeypatch):
    base = _make_git_tree(tmp_path, conf_text=DEFAULT_CONF)
    rft = _load_rft()
    monkeypatch.setattr(rft, "ROOT", tmp_path)
    monkeypatch.setattr(rft, "PRIVATE_SMOKE", ("tests/test_priv_smoke.py",))
    monkeypatch.setattr(rft, "_changed_files", lambda b: ["tools/mod.py"])
    monkeypatch.setattr(
        rft,
        "_run_selector",
        lambda files: SimpleNamespace(
            full=False,
            why_full=[],
            selected=[
                "tests/test_open_exported.py",
                "tests/test_open_excluded.py",
                "tests/test_priv_affected.py",
            ],
        ),
    )
    targets, note = rft.select_fast_targets(base, private_only=True)
    assert targets == [
        "tests/test_open_excluded.py",
        "tests/test_priv_affected.py",
        "tests/test_priv_smoke.py",
    ]
    assert "private-only" in note
    assert "public-ci" in note


@pytest.mark.parametrize("change, here", [
    ("edited", False), ("copy_of_closed", True), ("symlink", True), ("dropped_line", True), ("no_base", True)])
def test_changed_open_test_runs_once_unless_the_cloud_may_lack_it(tmp_path, monkeypatch, change, here):
    """Изменённый открытый тест идёт только в public-ci; здесь — когда preview мог его не взять."""
    path = "tests/test_open_exported.py"
    closed = "def test_closed(): assert 1\n"
    base = _make_git_tree(tmp_path, conf_text=DEFAULT_CONF, extra_files={"tests/test_priv_affected.py": closed})
    target = tmp_path / path
    target.write_text(closed if change == "copy_of_closed" else "def test_edited(): assert 2\n", encoding="utf-8")
    if change == "symlink":
        target.unlink()
        target.symlink_to("test_priv_affected.py")
    if change == "dropped_line":
        (tmp_path / ".github/repo-split.conf").write_text(DEFAULT_CONF.replace(f"INCLUDE={path}\n", ""), encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "pr"], cwd=tmp_path, check=True)
    rft = _load_rft()
    monkeypatch.setattr(rft, "ROOT", tmp_path)
    monkeypatch.setattr(rft, "PRIVATE_SMOKE", ("tests/test_priv_smoke.py",))
    monkeypatch.setattr(rft, "_changed_files", lambda b: [path])
    for full in (True, False):
        monkeypatch.setattr(
            rft, "_run_selector", lambda files, full=full: SimpleNamespace(full=full, why_full=["x"], selected=[path])
        )
        targets, _ = rft.select_fast_targets("" if change == "no_base" else base, private_only=True)
        assert (path in targets) is here, (change, full)


def test_private_only_reads_base_conf_so_new_pr_test_is_never_skipped(tmp_path, monkeypatch):
    base = _make_git_tree(tmp_path, conf_text=DEFAULT_CONF)
    # PR adds a brand-new test and registers it in PR's repo-split.conf, but base does not export it yet.
    new_test = tmp_path / "tests/test_brand_new.py"
    new_test.write_text("def test_new(): pass\n", encoding="utf-8")
    (tmp_path / ".github/repo-split.conf").write_text(
        DEFAULT_CONF + "INCLUDE=tests/test_brand_new.py\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "pr"], cwd=tmp_path, check=True)

    rft = _load_rft()
    monkeypatch.setattr(rft, "ROOT", tmp_path)
    monkeypatch.setattr(rft, "PRIVATE_SMOKE", ("tests/test_priv_smoke.py",))
    monkeypatch.setattr(rft, "_changed_files", lambda b: [".github/repo-split.conf", "tests/test_brand_new.py"])
    monkeypatch.setattr(
        rft,
        "_run_selector",
        lambda files: SimpleNamespace(full=True, why_full=["conf changed"], selected=[]),
    )
    targets, _ = rft.select_fast_targets(base, private_only=True)
    assert "tests/test_brand_new.py" in targets
    assert "tests/test_open_exported.py" not in targets


@pytest.mark.parametrize("line_dropped", [True, False])
def test_private_only_accepts_an_open_file_removed_together_with_its_line(tmp_path, monkeypatch, line_dropped):
    base = _make_git_tree(tmp_path, conf_text=DEFAULT_CONF)
    (tmp_path / "tools/mod.py").unlink()
    if line_dropped:
        (tmp_path / ".github/repo-split.conf").write_text(
            DEFAULT_CONF.replace("INCLUDE=tools/mod.py\n", ""), encoding="utf-8"
        )
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "pr"], cwd=tmp_path, check=True)
    rft = _load_rft()
    monkeypatch.setattr(rft, "ROOT", tmp_path)
    monkeypatch.setattr(rft, "PRIVATE_SMOKE", ("tests/test_priv_smoke.py",))
    monkeypatch.setattr(rft, "_changed_files", lambda b: ["tools/mod.py"])
    monkeypatch.setattr(
        rft, "_run_selector", lambda files: SimpleNamespace(full=True, why_full=["x"], selected=[])
    )
    if not line_dropped:
        with pytest.raises(RuntimeError, match="tools/mod.py"):
            rft.select_fast_targets(base, private_only=True)
        return
    targets, _ = rft.select_fast_targets(base, private_only=True)
    assert "tests/test_priv_affected.py" in targets and "tests/test_open_exported.py" not in targets


def test_private_only_runs_a_closed_test_in_a_directory_that_replaced_an_open_file(tmp_path, monkeypatch):
    base = _make_git_tree(tmp_path, conf_text=DEFAULT_CONF)
    (tmp_path / "tools/mod.py").unlink()
    (tmp_path / "tools/mod.py").mkdir()
    (tmp_path / "tools/mod.py/test_internal.py").write_text("def test_ok(): pass\n")
    (tmp_path / ".github/repo-split.conf").write_text(
        DEFAULT_CONF.replace("INCLUDE=tools/mod.py\n", ""), encoding="utf-8"
    )
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "pr"], cwd=tmp_path, check=True)
    rft = _load_rft()
    monkeypatch.setattr(rft, "ROOT", tmp_path)
    monkeypatch.setattr(rft, "PRIVATE_SMOKE", ("tests/test_priv_smoke.py",))
    monkeypatch.setattr(rft, "_changed_files", lambda b: ["tools/mod.py/test_internal.py"])
    monkeypatch.setattr(
        rft, "_run_selector", lambda files: SimpleNamespace(full=True, why_full=["x"], selected=[])
    )
    targets, _ = rft.select_fast_targets(base, private_only=True)
    assert "tools/mod.py/test_internal.py" in targets


@pytest.mark.parametrize("bad_conf", [
    None,
    "PUBLIC_REPO=example/core\nSCHEME=subtree\nPREFIX=app\n",
    "PUBLIC_REPO=example/core\nSCHEME=snapshot\nPREFIX=.\nINCLUDE=tests/test_open_exported.py\nINCLUDE=\n",
    "PUBLIC_REPO=example/core\nSCHEME=snapshot\nPREFIX=.\nINCLUDE=tests/test_open_exported.py:/abs\n",
    "PUBLIC_REPO=example/core\nSCHEME=snapshot\nPREFIX=.\nINCLUDE=tests/test_open_exported.py:\n",
    "PUBLIC_REPO=example/core\nSCHEME=snapshot\nPREFIX=..\nINCLUDE=tests/test_open_exported.py\n",
    "PUBLIC_REPO=example/core\nSCHEME=snapshot\nPREFIX=.\nINCLUDE=tests/test_open_exported.py\nEXCLUDE=/abs\n",
    "PUBLIC_REPO=example/core\nSCHEME=snapshot\nPREFIX=.\nINCLUDE=tests/test_open_exported.py \n",
    "PUBLIC_REPO=example/core\nSCHEME=snapshot\nPREFIX=.\nINCLUDE=tests/test_open_exported.py\r\n",
    "PUBLIC_REPO=example/core\nSCHEME=snapshot\nPREFIX=.\nINCLUDE=tests/does_not_exist.py\n",
    "PUBLIC_REPO=example/core\nSCHEME=snapshot\nPREFIX=.\nINCLUDE=tests/test_open_exported.py:tests/dup.py\nINCLUDE=tests/test_priv_affected.py:tests/dup.py\n",
])
def test_private_only_fails_closed_on_malformed_or_missing_conf(tmp_path, monkeypatch, bad_conf):
    base = _make_git_tree(tmp_path, conf_text=bad_conf)
    rft = _load_rft()
    monkeypatch.setattr(rft, "ROOT", tmp_path)
    monkeypatch.setattr(rft, "PRIVATE_SMOKE", ("tests/test_priv_smoke.py",))
    monkeypatch.setattr(rft, "_changed_files", lambda b: ["tools/mod.py"])
    with pytest.raises(RuntimeError):
        rft.select_fast_targets(base, private_only=True)


def test_private_only_full_and_wide_graph_keep_all_private_tests(tmp_path, monkeypatch):
    extra = {f"tests/test_priv_{i:02d}.py": "def test_ok(): pass\n" for i in range(25)}
    base = _make_git_tree(tmp_path, conf_text=DEFAULT_CONF, extra_files=extra)
    rft = _load_rft()
    monkeypatch.setattr(rft, "ROOT", tmp_path)
    monkeypatch.setattr(rft, "PRIVATE_SMOKE", ("tests/test_priv_smoke.py",))
    monkeypatch.setattr(rft, "_changed_files", lambda b: [".github/workflows/ci.yml"])

    # Full-trigger runs every private test (never drops to smoke-only).
    monkeypatch.setattr(
        rft,
        "_run_selector",
        lambda files: SimpleNamespace(full=True, why_full=["ci.yml: full"], selected=[]),
    )
    full_targets, _ = rft.select_fast_targets(base, private_only=True)
    for rel in extra:
        assert rel in full_targets
    assert "tests/test_open_excluded.py" in full_targets
    assert "tests/test_open_exported.py" not in full_targets

    # Wide private graph (> MAX_FAST_FILES) keeps all 25 affected private tests without truncation.
    monkeypatch.setattr(
        rft,
        "_run_selector",
        lambda files: SimpleNamespace(full=False, why_full=[], selected=[*extra, "tests/test_open_exported.py"]),
    )
    wide_targets, _ = rft.select_fast_targets(base, private_only=True)
    assert len(wide_targets) == 26  # 25 affected private + 1 private smoke
    assert "tests/test_open_exported.py" not in wide_targets


def test_private_only_manifest_only_and_cli_dry_run(tmp_path, monkeypatch, capsys):
    base = _make_git_tree(tmp_path, conf_text=DEFAULT_CONF)
    rft = _load_rft()
    monkeypatch.setattr(rft, "ROOT", tmp_path)
    monkeypatch.setattr(rft, "PRIVATE_SMOKE", ("tests/test_priv_smoke.py",))
    monkeypatch.setattr(rft, "_changed_files", lambda b: ["manifest.yaml"])
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("HW_SPLIT_CONF_REF", raising=False)
    monkeypatch.delenv("HW_CI_BASE_SHA", raising=False)
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    rc = rft.main(["--base", base, "--private-only", "--dry-run"])
    assert rc == 0
    assert "tests/test_priv_smoke.py" in capsys.readouterr().out


def test_private_only_keeps_changed_test_outside_selector_dirs_and_non_test_remap(tmp_path, monkeypatch):
    conf = (
        DEFAULT_CONF
        + "INCLUDE=tests/test_priv_affected.py:tests/ordinary_module.py\n"
    )
    base = _make_git_tree(
        tmp_path,
        conf_text=conf,
        extra_files={"tools/custom-pkg/test_build.py": "def test_b(): pass\n"},
    )
    rft = _load_rft()
    monkeypatch.setattr(rft, "ROOT", tmp_path)
    monkeypatch.setattr(rft, "PRIVATE_SMOKE", ("tests/test_priv_smoke.py",))
    monkeypatch.setattr(
        rft,
        "_changed_files",
        lambda b: ["tools/custom-pkg/test_build.py", "tests/test_priv_affected.py"],
    )
    monkeypatch.setattr(
        rft,
        "_run_selector",
        lambda files: SimpleNamespace(full=False, why_full=[], selected=[]),
    )
    targets, _ = rft.select_fast_targets(base, private_only=True)
    # Directly changed private test outside test_select.TEST_DIRS is never dropped,
    # and a test remapped to a non-test public name is never excluded.
    assert "tools/custom-pkg/test_build.py" in targets
    assert "tests/test_priv_affected.py" in targets


def test_private_only_push_mode_reads_head_conf_separately_from_diff_base(tmp_path, monkeypatch):
    base = _make_git_tree(tmp_path, conf_text=DEFAULT_CONF)
    # Push commit adds EXCLUDE for tests/test_open_exported.py on HEAD.
    (tmp_path / ".github/repo-split.conf").write_text(
        DEFAULT_CONF + "EXCLUDE=tests/test_open_exported.py\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "exclude exported test"], cwd=tmp_path, check=True)

    rft = _load_rft()
    monkeypatch.setattr(rft, "ROOT", tmp_path)
    monkeypatch.setattr(rft, "PRIVATE_SMOKE", ("tests/test_priv_smoke.py",))
    monkeypatch.setattr(rft, "_changed_files", lambda b: [".github/repo-split.conf"])
    monkeypatch.setattr(
        rft,
        "_run_selector",
        lambda files: SimpleNamespace(full=True, why_full=["conf changed"], selected=[]),
    )
    # With split_conf_ref="" (push to main), HEAD's conf is used so newly excluded test runs in private CI.
    targets, _ = rft.select_fast_targets(base, private_only=True, split_conf_ref="")
    assert "tests/test_open_exported.py" in targets


def test_private_only_companion_change_pulls_wrapper_suites(tmp_path, monkeypatch):
    base = _make_git_tree(
        tmp_path,
        conf_text=DEFAULT_CONF,
        extra_files={
            "tools/codex-companion-backport/test_build.py": "def test_b(): pass\n",
            "tests/test_companion_builds.py": "def test_w(): pass\n",
            "tests/test_companion_busy_package.py": "def test_p(): pass\n",
        },
    )
    rft = _load_rft()
    monkeypatch.setattr(rft, "ROOT", tmp_path)
    monkeypatch.setattr(rft, "PRIVATE_SMOKE", ("tests/test_priv_smoke.py",))
    monkeypatch.setattr(rft, "_changed_files", lambda b: ["tools/codex-companion-backport/test_build.py"])
    monkeypatch.setattr(
        rft,
        "_run_selector",
        lambda files: SimpleNamespace(full=False, why_full=[], selected=[]),
    )
    targets, _ = rft.select_fast_targets(base, private_only=True)
    assert "tests/test_companion_builds.py" in targets
    assert "tests/test_companion_busy_package.py" in targets
    assert "tools/codex-companion-backport/test_build.py" in targets


@pytest.mark.parametrize("new_line,private", [("INCLUDE=tests/o:tests/o\n", False), ("INCLUDE=tools/mod.py\n", True)])
def test_private_only_runs_every_test_of_a_dropped_line(tmp_path, monkeypatch, new_line, private):
    """Тот же путь в виде x:x — та же строка; настоящая замена строки возвращает её тесты в закрытый прогон."""
    (tmp_path / "tests/o").mkdir(parents=True)
    for name in ("test_a.py", "with space/test_b.py"):
        (tmp_path / "tests/o" / name).parent.mkdir(exist_ok=True)
        (tmp_path / "tests/o" / name).write_text("def test_ok(): pass\n")
    conf = "SCHEME=snapshot\nPREFIX=.\nINCLUDE=tests/o\n"
    base = _make_git_tree(tmp_path, conf_text=conf)
    (tmp_path / ".github/repo-split.conf").write_text(conf.replace("INCLUDE=tests/o\n", new_line), encoding="utf-8")
    (tmp_path / "tests/o/test_new.py").write_text("def test_ok(): pass\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "pr"], cwd=tmp_path, check=True)
    rft = _load_rft()
    monkeypatch.setattr(rft, "ROOT", tmp_path)
    monkeypatch.setattr(rft, "PRIVATE_SMOKE", ("tests/test_priv_smoke.py",))
    monkeypatch.setattr(rft, "_changed_files", lambda b: ["tests/o/test_new.py"])
    monkeypatch.setattr(
        rft, "_run_selector", lambda files: SimpleNamespace(full=True, why_full=["x"], selected=[])
    )
    targets, _ = rft.select_fast_targets(base, private_only=True)
    for name in ("test_a.py", "with space/test_b.py"):
        assert (f"tests/o/{name}" in targets) is private, name
    assert "tests/o/test_new.py" in targets  # новый файл идёт в закрытом прогоне
