"""Unit tests for .github/checks/split_drift_guard.py."""
from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_guard():
    spec = importlib.util.spec_from_file_location(
        "split_drift_guard_mod", ROOT / ".github" / "checks" / "split_drift_guard.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_repo(
    tmp_path: Path,
    files: dict[str, str],
    *,
    conf: str,
    decisions: str,
) -> Path:
    all_files = {
        ".github/repo-split.conf": conf,
        ".github/repo-split.decisions": decisions,
        **files,
    }
    for rel, body in all_files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body.encode("utf-8"))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    return tmp_path


def _base_open_files(count: int = 18) -> dict[str, str]:
    return {f"pkg/mod_{i:02d}.py": f"VAL = {i}\n" for i in range(count)}


def _base_conf(extra_includes: list[str] | None = None, count: int = 18) -> str:
    lines = [
        "PUBLIC_REPO=example/core",
        "SCHEME=snapshot",
        "PREFIX=.",
        *[f"INCLUDE=pkg/mod_{i:02d}.py" for i in range(count)],
        *(f"INCLUDE={p}" for p in (extra_includes or [])),
    ]
    return "\n".join(lines) + "\n"


def _base_decisions(extra: list[str] | None = None) -> str:
    lines = [
        "private\t.github/\tprivate CI config",
        *(extra or []),
    ]
    return "\n".join(lines) + "\n"


def test_clean_repo_and_edits_to_already_open_file_pass_without_re_signing_blob(tmp_path):
    """PR #1091 regression: modifying an already-open file needs no blob40 refresh."""
    files = _base_open_files()
    files["pkg/mod_00.py"] = "VAL = 999  # edited without touching decisions\n"
    repo = _make_repo(
        tmp_path,
        files,
        conf=_base_conf(),
        decisions=_base_decisions([f"public\tpkg/mod_00.py\t{'0'*40}\t-\told reviewed blob"]),
    )
    mod = _load_guard()
    rc, summary = mod.check_repo(repo)
    assert rc == 0, summary
    assert summary["private"] == 2  # .github/repo-split.{conf,decisions}
    assert summary["total"] == 20


def test_every_key_export_reads_is_known_to_the_guard(tmp_path):
    export = (Path(__file__).resolve().parents[1] / "tools/repo-split/export.sh").read_text(encoding="utf-8")
    mod = _load_guard()
    assert set(re.findall(r"\$\(conf ([A-Z_]+)\)", export)) <= mod.ALLOWED_CONF_KEYS
    repo = _make_repo(tmp_path, _base_open_files(), conf=_base_conf() + "DENY_PATHS_EXTRA=^secret/\n",
                      decisions=_base_decisions())
    rc, summary = mod.check_repo(repo)
    assert rc == 0, summary


def test_unclassified_new_file_fails(tmp_path):
    files = _base_open_files()
    files["pkg/brand_new.py"] = "X = 1\n"
    repo = _make_repo(tmp_path, files, conf=_base_conf(), decisions=_base_decisions())
    mod = _load_guard()
    rc, summary = mod.check_repo(repo)
    assert rc == 1
    assert any(f["check"] == "unclassified" and f["path"] == "pkg/brand_new.py" for f in summary["findings"])


def test_conflict_between_include_and_private_rule_fails(tmp_path):
    files = _base_open_files()
    repo = _make_repo(
        tmp_path,
        files,
        conf=_base_conf(),
        decisions=_base_decisions(["private\tpkg/mod_00.py\tconflicting rule"]),
    )
    mod = _load_guard()
    rc, summary = mod.check_repo(repo)
    assert rc == 1
    assert any(f["check"] == "conflict" and f["path"] == "pkg/mod_00.py" for f in summary["findings"])


def test_10_percent_ceiling_is_advisory_by_default_and_hard_with_strict_flag(tmp_path, capsys):
    # 18 open + 3 private = 21 total -> 3*100=300 > 21*10=210 -> oversized
    files = _base_open_files(18)
    files["priv/secret_logic.py"] = "SECRET = 1\n"
    repo = _make_repo(
        tmp_path,
        files,
        conf=_base_conf(count=18),
        decisions=_base_decisions(["private\tpriv/\tbusiness logic"]),
    )
    mod = _load_guard()
    rc, summary = mod.check_repo(repo)
    assert rc == 0, summary
    assert summary["findings"] == []
    assert any(w["check"] == "oversized" for w in summary["warnings"])
    assert mod.main(["--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "::warning" in out and "не открывай приватные файлы ради процента" in out

    # Opt-in strict mode still rejects > max_private_pct.
    rc_strict, summary_strict = mod.check_repo(repo, strict_max_private_pct=True)
    assert rc_strict == 1
    assert any(f["check"] == "oversized" for f in summary_strict["findings"])
    assert summary_strict["warnings"] == []
    assert mod.main(["--repo", str(repo), "--strict-max-private-pct"]) == 1
    assert "[oversized]" in capsys.readouterr().err


def test_advisory_oversized_never_masks_blocking_safety_checks(tmp_path, capsys):
    # 18 open + 3 private (oversized > 10%) combined with unclassified, conflict, and private_import.
    files = _base_open_files(18)
    files["priv/internal.py"] = "SECRET = 1\n"
    files["pkg/brand_new.py"] = "NEW = 1\n"
    files["pkg/mod_00.py"] = "from priv import internal\n"
    repo = _make_repo(
        tmp_path,
        files,
        conf=_base_conf(count=18),
        decisions=_base_decisions([
            "private\tpriv/\tbusiness logic",
            "private\tpkg/mod_01.py\tconflicting rule",
        ]),
    )
    mod = _load_guard()
    rc, summary = mod.check_repo(repo)
    assert rc == 1
    checks = {f["check"] for f in summary["findings"]}
    assert {"unclassified", "conflict", "private_import"} <= checks
    assert "oversized" not in checks
    assert any(w["check"] == "oversized" for w in summary["warnings"])
    assert mod.main(["--repo", str(repo)]) == 1
    captured = capsys.readouterr()
    assert "::warning" in captured.out
    assert "[unclassified]" in captured.err
    assert "[conflict]" in captured.err
    assert "[private_import]" in captured.err


@pytest.mark.parametrize("open_files,room,warned", [(18, 0, True), (99, 9, False)])
def test_room_counts_private_files_that_still_fit_and_warns_early(tmp_path, capsys, open_files, room, warned):
    repo = _make_repo(tmp_path, _base_open_files(open_files), conf=_base_conf(count=open_files),
                      decisions=_base_decisions())
    guard = _load_guard()
    _, summary = guard.check_repo(repo)
    total, private = summary["total"], summary["private"]
    fits = 0
    while (private + fits + 1) * 100 <= (total + fits + 1) * 10:
        fits += 1
    assert summary["room"] == fits == room
    assert guard.main(["--repo", str(repo)]) == 0
    assert ("::warning" in capsys.readouterr().out) is warned


def test_ceiling_of_100_percent_has_no_limit(tmp_path, capsys):
    repo = _make_repo(tmp_path, _base_open_files(), conf=_base_conf(), decisions=_base_decisions())
    assert _load_guard().main(["--repo", str(repo), "--max-private-pct", "100"]) == 0
    out = capsys.readouterr().out
    assert "без предела" in out and "::warning" not in out


def test_open_file_importing_private_module_fails_unless_accepted_depends(tmp_path):
    files = _base_open_files(27)
    files["priv/internal.py"] = "X = 1\n"
    files["pkg/mod_00.py"] = "from priv import internal\n"
    repo = _make_repo(
        tmp_path,
        files,
        conf=_base_conf(count=27),
        decisions=_base_decisions(["private\tpriv/\tinternal module"]),
    )
    mod = _load_guard()
    rc, summary = mod.check_repo(repo)
    assert rc == 1
    assert any(
        f["check"] == "private_import" and f["path"] == "pkg/mod_00.py" and "priv/internal.py" in f["private"]
        for f in summary["findings"]
    )

    # With an explicit depends decision in repo-split.decisions, it passes.
    (repo / ".github/repo-split.decisions").write_text(
        _base_decisions([
            "private\tpriv/\tinternal module",
            f"depends\tpkg/mod_00.py\t{'a'*40}\tpriv/internal.py\tpublic stub provided",
        ]),
        encoding="utf-8",
    )
    rc2, summary2 = mod.check_repo(repo)
    assert rc2 == 0, summary2


def test_malformed_crlf_conf_returns_exit_2(tmp_path):
    files = _base_open_files()
    repo = _make_repo(
        tmp_path,
        files,
        conf=_base_conf().replace("\n", "\r\n"),
        decisions=_base_decisions(),
    )
    mod = _load_guard()
    assert mod.main(["--repo", str(repo)]) == 2


def test_exclude_is_recursive_on_public_path_only_and_dup_checked_before_exclude(tmp_path):
    files = _base_open_files(20)
    files["pub_src/sub/a.py"] = "A = 1\n"
    files["pub_src/sub/b.py"] = "B = 2\n"
    # Recursive EXCLUDE on public path `remapped/sub` excludes both files.
    conf = _base_conf(["pub_src:remapped"], count=20) + "EXCLUDE=remapped/sub\n"
    repo = _make_repo(
        tmp_path,
        files,
        conf=conf,
        decisions=_base_decisions(["private\tpub_src/\texcluded subfiles"]),
    )
    mod = _load_guard()
    rc, summary = mod.check_repo(repo, max_private_pct=25)
    assert rc == 0, summary
    assert summary["public"] == 20

    # Duplicate destination before EXCLUDE must fail with rc=2 (matching export.sh).
    bad_conf = _base_conf(["pub_src/sub/a.py:dup.py", "pub_src/sub/b.py:dup.py"], count=20) + "EXCLUDE=dup.py\n"
    (repo / ".github/repo-split.conf").write_text(bad_conf, encoding="utf-8")
    assert mod.main(["--repo", str(repo)]) == 2


def test_symlink_in_include_and_unknown_key_and_extra_colon_return_exit_2(tmp_path):
    files = _base_open_files()
    repo = _make_repo(tmp_path, files, conf=_base_conf(), decisions=_base_decisions())
    mod = _load_guard()

    # Unknown config key -> rc=2
    (repo / ".github/repo-split.conf").write_text(_base_conf() + "INCLUD=pkg/mod_00.py\n", encoding="utf-8")
    assert mod.main(["--repo", str(repo)]) == 2

    # Extra colon in dst -> rc=2
    (repo / ".github/repo-split.conf").write_text(_base_conf(["pkg/mod_00.py:a:b"]), encoding="utf-8")
    assert mod.main(["--repo", str(repo)]) == 2

    # File/directory collision in INCLUDE destination (`alpha:docs` + `beta:docs/page`) -> rc=2
    (repo / ".github/repo-split.conf").write_text(
        _base_conf(["pkg/mod_00.py:docs", "pkg/mod_01.py:docs/page"], count=0),
        encoding="utf-8",
    )
    assert mod.main(["--repo", str(repo)]) == 2
    (repo / ".github/repo-split.conf").write_text(
        _base_conf(["pkg/mod_01.py:docs/page", "pkg/mod_00.py:docs"], count=0),
        encoding="utf-8",
    )
    assert mod.main(["--repo", str(repo)]) == 2

    # @ and + are rejected by export.sh REL_RE even when source files ARE tracked -> rc=2
    for bad_path in ("pkg/a@b.py", "pkg/a+b.py"):
        (repo / bad_path).write_text("X = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", bad_path], cwd=repo, check=True)
        (repo / ".github/repo-split.conf").write_text(_base_conf([bad_path]), encoding="utf-8")
        with pytest.raises(ValueError, match="некорректный путь"):
            mod.check_repo(repo)
        (repo / ".github/repo-split.conf").write_text(
            _base_conf([f"pkg/mod_00.py:{bad_path}"]), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="некорректный путь"):
            mod.check_repo(repo)

    # Symlink in INCLUDE -> rc=2
    (repo / "pkg/link.py").symlink_to("mod_00.py")
    subprocess.run(["git", "add", "pkg/link.py"], cwd=repo, check=True)
    (repo / ".github/repo-split.conf").write_text(_base_conf(["pkg/link.py"]), encoding="utf-8")
    assert mod.main(["--repo", str(repo)]) == 2


def test_remapped_public_path_checks_conflict_and_depends_key_and_relative_imports(tmp_path):
    files = _base_open_files(27)
    files["priv/secret_helper.py"] = "S = 1\n"
    files["open_src/helper_copy.py"] = "from . import secret_helper\n"
    # Remapped into priv/public_view.py (under private rule priv/, where priv/public_view.py does NOT exist).
    repo = _make_repo(
        tmp_path,
        files,
        conf=_base_conf(["open_src/helper_copy.py:priv/public_view.py"], count=27),
        decisions=_base_decisions(["private\tpriv/\tprivate dir"]),
    )
    mod = _load_guard()
    rc, summary = mod.check_repo(repo)
    assert rc == 1
    assert any(f["check"] == "conflict" and f["path"] == "priv/public_view.py" for f in summary["findings"])
    assert any(
        f["check"] == "private_import" and f["public_path"] == "priv/public_view.py"
        and "priv/secret_helper.py" in f["private"]
        for f in summary["findings"]
    )

    # Even when priv/public_view.py exists as a tracked file, a directory rule `priv/` still conflicts
    # (matching audit.py:648-650: only an exact file rule at PREFIX=. is excluded).
    (repo / "priv/public_view.py").write_text("ORIG = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "priv/public_view.py"], cwd=repo, check=True)
    (repo / ".github/repo-split.decisions").write_text(
        _base_decisions([
            "private\tpriv/\tprivate dir",
            f"depends\tpriv/public_view.py\t{'b'*40}\tpriv/secret_helper.py\tverified remapped dep",
        ]),
        encoding="utf-8",
    )
    rc_dir, summary_dir = mod.check_repo(repo, max_private_pct=20)
    assert rc_dir == 1
    assert any(f["check"] == "conflict" and f["path"] == "priv/public_view.py" for f in summary_dir["findings"])

    # With an exact file rule for priv/public_view.py (and PREFIX=.), the replacement is allowed.
    (repo / ".github/repo-split.decisions").write_text(
        _base_decisions([
            "private\tpriv/secret_helper.py\tprivate helper",
            "private\tpriv/public_view.py\tprivate original replaced by open copy",
            f"depends\tpriv/public_view.py\t{'b'*40}\tpriv/secret_helper.py\tverified remapped dep",
        ]),
        encoding="utf-8",
    )
    rc_exact, summary_exact = mod.check_repo(repo, max_private_pct=20)
    assert rc_exact == 0, summary_exact


def test_rev_mode_checks_exact_commit_tree_not_index(tmp_path):
    files = _base_open_files(27)
    files["priv/secret.py"] = "S = 1\n"
    repo = _make_repo(
        tmp_path,
        files,
        conf=_base_conf(count=27),
        decisions=_base_decisions(["private\tpriv/secret.py\tprivate"]),
    )
    subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "clean"], cwd=repo, check=True)
    clean_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    # Stage an unclassified file in the index without committing: index check fails, rev check passes.
    (repo / "untracked_staged.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "untracked_staged.py"], cwd=repo, check=True)
    mod = _load_guard()
    assert mod.main(["--repo", str(repo)]) == 1
    assert mod.main(["--repo", str(repo), "--git-repo", str(repo), "--rev", clean_sha]) == 0
