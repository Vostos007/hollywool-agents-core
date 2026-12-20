"""Private portfolio discovery and documentation evidence."""


def index(dev):
    from hw_project_index import render

    return render(dev)


def test_group_worktrees_prefer_catalogued_checkout_and_keep_history(tmp_path):
    repo = tmp_path / ".shopware-repository" / ".git"
    (repo / "worktrees" / "sample").mkdir(parents=True)
    shop = tmp_path / "Shop (old)"
    (shop / "docs").mkdir(parents=True)
    (shop / ".git").write_text(
        "gitdir: ../.shopware-repository/.git/worktrees/sample\n"
    )
    (shop / "docs/index.md").write_text("Private body")
    (shop / "README.md").write_text("Secret body")
    (tmp_path / "README.md").write_text(
        "| [Shop](Shop%20%28old%29/) | Retail | Stale deployment promise |\n"
        "| [Archived](Archived/) | Old work | Closed |\n"
    )
    text = index(tmp_path)
    assert "1 Git stores, 1 unverified" in text
    assert "Shop%20%28old%29/" in text
    assert "| Retail | 2 |" in text
    assert "docs/index.md)" in text and "| Changes |" in text
    assert "Archived | Old work | Unverified" in text
    for private in ("body", ".shopware-repository", "deployment promise", "Closed"):
        assert private not in text


def test_discovery_rejects_out_of_scope_paths_and_preserves_paused_checkout(tmp_path):
    dev = tmp_path / "Dev"
    dev.mkdir()
    root = dev / "Dashboard"
    (root / ".git").mkdir(parents=True)
    (dev / "alias").symlink_to(root, target_is_directory=True)
    (root / "docs").symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / "index.md").touch()
    (dev / "outside").mkdir()
    (dev / "outside/.git").write_text("gitdir: /external/.git/worktrees/repo")
    before = set(dev.rglob("*"))
    text = index(dev)
    assert "1 unreadable or unsupported" in text
    assert "Dashboard" in text and "Purpose missing" in text
    assert "alias" not in text and "external" not in text
    assert "Overview, Contents, Changes" in text
    assert set(dev.rglob("*")) == before


def test_reject_unsafe_catalogue_paths_and_escape_markup(tmp_path):
    (tmp_path / "README.md").write_text(
        "| [Bad](..%2Fother/) | Unrelated | ignored |\n"
        "| [Good](Good/) | <b>Test</b> [click](example) | ignored |\n"
    )
    text = index(tmp_path)
    assert "Unrelated" not in text and "ignored" not in text
    assert "&lt;b&gt;" in text and "[click](example)" not in text


def test_night_refreshes_only_private_index_when_project_structure_changes(tmp_path, monkeypatch):
    from hw_outcome_cli import nightly

    monkeypatch.setenv("HOME", str(tmp_path))
    dev = tmp_path / "Dev"
    repo = dev / "hollywool-agents"
    (repo / ".git").mkdir(parents=True)
    (dev / "Dashboard" / ".git").mkdir(parents=True)
    root = tmp_path / "outcomes"
    root.mkdir(mode=0o700)
    path = root / "portfolio.md"
    nightly(root, [], repo=tmp_path)
    assert not path.exists()
    assert "index updated" in "\n".join(nightly(root, [], repo=repo))
    original = path.read_bytes()
    assert b"Dashboard" in original and path.stat().st_mode & 0o077 == 0
    stamp = path.stat().st_mtime_ns
    assert "index unchanged" in "\n".join(nightly(root, [], repo=repo))
    assert stamp == path.stat().st_mtime_ns
    (repo / "README.md").write_text("Private text")
    nightly(root, [], repo=repo)
    assert b"Overview](" in path.read_bytes() and b"Private text" not in path.read_bytes()
    assert (root / "portfolio.previous.md").read_bytes() == original
    assert list((dev / "Dashboard").iterdir()) == [dev / "Dashboard" / ".git"]
    path.unlink()
    path.symlink_to(repo / "README.md")
    lines = nightly(root, [], repo=repo)
    assert "index unavailable" in "\n".join(lines)
    assert "Product outcomes" in lines[0]
    assert (repo / "README.md").read_text() == "Private text"


def test_night_reports_an_alias_without_scanning_it(tmp_path, monkeypatch):
    from hw_project_index import refresh

    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "Dev" / "hollywool-agents"
    repo.mkdir(parents=True)
    alias = tmp_path / "shortcut"
    alias.symlink_to(repo, target_is_directory=True)
    root = tmp_path / "outcomes"
    root.mkdir(mode=0o700)
    assert "index skipped" in "\n".join(refresh(root, alias))
    assert not list(root.iterdir())
    assert refresh(root, None) == []
