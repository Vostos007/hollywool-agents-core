"""Private, read-only portfolio view. Never activate projects or read their content."""

import os
import re
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import unquote

# Only the project and purpose columns of the Dev directory's catalogue are relevant.
_ROW = re.compile(r"^\|\s*\[[^]]+\]\(([^)]+)\)\s*\|\s*([^|]+)\|")
_DOCUMENTS = {
    "Overview": ("README.md", "README.rst", "README"),
    "Contents": ("docs/README.md", "docs/index.md", "INDEX.md", "docs/INDEX.md"),
    "Changes": ("CHANGELOG.md", "docs/CHANGELOG.md", "CHANGES.md"),
}


def _plain(value):
    return re.sub(r"([\\`*_{}\[\]()|!#])", r"\\\1", escape(" ".join(value.split())))


def _catalogue(dev):
    source = dev / "README.md"
    if source.is_symlink() or not source.is_file():
        return {}
    rows = {}
    with source.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            match = _ROW.match(line)
            if match:
                name = unquote(match[1]).rstrip("/")
                if name not in ("", ".", "..") and "/" not in name:
                    rows[name] = _plain(match[2])
    return rows


def _common(dev, root):
    """Recognize ordinary roots and standard linked worktrees within Dev."""
    marker = root / ".git"
    if marker.is_symlink():
        raise ValueError
    if marker.is_dir():
        return marker
    if not marker.is_file():
        return None
    with marker.open("rb") as stream:
        prefix, _, path = stream.readline(4096).strip().partition(b": ")
    if prefix != b"gitdir" or not path:
        raise ValueError
    gitdir = root / path.decode()
    if ".." in gitdir.parts:
        # Normalize relative pointers before inspecting any target metadata.
        gitdir = Path(os.path.normpath(gitdir))
    if not gitdir.is_relative_to(dev) or gitdir.parent.name != "worktrees":
        raise ValueError
    common = gitdir.parent.parent
    if common.name != ".git" or common.parent.parent != dev:
        raise ValueError
    if any(p.is_symlink() for p in (common.parent, common, gitdir.parent, gitdir)):
        raise ValueError
    if not gitdir.is_dir():
        raise ValueError
    return common


def _docs(root):
    links, missing = [], []
    directory = root / "docs"
    if not directory.is_symlink() and directory.is_dir():
        links.append(f"[Docs]({directory.as_uri()}/)")
    for label, paths in _DOCUMENTS.items():
        for path in paths:
            candidate = root / path
            if (
                not candidate.parent.is_symlink()
                and not candidate.is_symlink()
                and candidate.is_file()
            ):
                links.append(f"[{label}]({candidate.as_uri()})")
                break
        else:
            missing.append(label)
    return ", ".join(links) or "None found", ", ".join(missing) or "None"


def render(dev: Path, *, dated=True) -> str:
    """Return a Markdown snapshot for private storage, independent of working directory."""
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    prefix = f"Observed {stamp}. " if dated else ""
    dev = dev.resolve(strict=True)
    catalogue = _catalogue(dev)
    groups = defaultdict(list)
    skipped = 0
    for root in dev.iterdir():
        try:
            if root.is_symlink() or not root.is_dir():
                continue
            common = _common(dev, root)
            if common:
                groups[common].append(root)
        except (OSError, ValueError):
            skipped += 1

    rows = []
    seen = set()
    for common, roots in groups.items():
        # Prefer the named owner checkout over its hidden storage checkout (Shopware).
        root = min(
            roots, key=lambda p: (p.name not in catalogue, p != common.parent, p.name)
        )
        seen.update(p.name for p in roots)
        try:
            docs, gaps = _docs(root)
        except OSError:
            docs, gaps = "Unavailable", "Unknown"
        purpose = catalogue.get(root.name, "Purpose missing from Dev catalogue")
        rows.append(
            (
                root.name,
                (
                    f"| [{_plain(root.name)}]({root.as_uri()}/) | {purpose} | "
                    f"{len(roots)} | {docs} | {gaps} |"
                ),
            )
        )
    for name in catalogue.keys() - seen:
        rows.append(
            (
                name,
                f"| {_plain(name)} | {catalogue[name]} | Unverified | Unknown | Unknown |",
            )
        )

    return "\n".join(
        [
            "# Private project index",
            "",
            (
                f"{prefix}"
                f"{len(groups)} Git stores, {len(catalogue.keys() - seen)} unverified catalogue entries, "
                f"{skipped} unreadable or unsupported paths."
            ),
            "",
            (
                "Only direct Git checkouts in Dev are counted. Separate clones may share a product. "
                "Purposes come from the Dev README. Missing means no conventional file was found. "
                "Presence does not verify accuracy, deployment or activity. Paused projects stay paused."
            ),
            "",
            "| Project | Purpose | Checkouts | Local evidence | Missing documents |",
            "| --- | --- | --- | --- | --- |",
            *(row for _, row in sorted(rows, key=lambda pair: pair[0].casefold())),
            "",
        ]
    )


def _replace(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def refresh(root, repo):
    """Update the private index only for the existing home workspace night."""
    import hw_outcomes as ledger

    dev = Path.home() / "Dev"
    if repo is None:
        return []
    if repo != dev / "hollywool-agents":
        return ["- Private project index skipped. Expected the canonical workspace path."]
    try:
        ledger.private(root, True)
        ledger.require(not dev.is_symlink() and not repo.is_symlink() and repo.is_dir())
        path = root / "portfolio.md"
        backup = root / "portfolio.previous.md"
        content = render(dev, dated=False).encode()
        if os.path.lexists(path):
            ledger.private(path)
            previous = path.read_bytes()
            if content == previous:
                return ["- Private project index unchanged."]
            ledger.require(previous.startswith(b"# Private project index\n"))
            if os.path.lexists(backup):
                ledger.private(backup)
                ledger.require(backup.read_bytes().startswith(b"# Private project index\n"))
            _replace(backup, previous)
        _replace(path, content)
        return ["- Private project index updated."]
    except (OSError, ValueError):
        return ["- Private project index unavailable. Check workspace and previous snapshot."]
