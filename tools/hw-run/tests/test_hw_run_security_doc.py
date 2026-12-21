"""DOC-02/DOC-03: HW_RUN_SECURITY.md lists every reviewed constant, so the document
cannot drift from the code again (the `~/.local/share/uv` bind was missing)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run  # noqa: E402

DOC = Path(__file__).resolve().parents[3] / "docs" / "HW_RUN_SECURITY.md"


def _text() -> str:
    return DOC.read_text(encoding="utf-8")


def test_home_ro_items_are_documented():
    """Every read-only HOME bind of a review is named in the document."""
    text = _text()
    missing = [rel for rel in hw_run.HOME_RO if f"~/{rel}" not in text]
    assert not missing, f"HW_RUN_SECURITY.md does not list HOME_RO: {missing}"


def test_mcp_allow_names_and_commands_are_documented():
    """The allowlist is documented by server name AND by the command it starts."""
    text = _text()
    missing = [f"{name} ({command})" for name, command in hw_run.MCP_ALLOW.items()
               if name not in text or command not in text]
    assert not missing, f"HW_RUN_SECURITY.md does not list MCP_ALLOW: {missing}"


def test_service_dirs_are_documented():
    """Every program folder an overlay keeps readable is named in the document."""
    text = _text()
    missing = [f"{exe} ~/{rel}" for exe, rels in hw_run.SERVICE_DIRS.items() for rel in rels
               if f"~/{rel}" not in text]
    assert not missing, f"HW_RUN_SECURITY.md does not list SERVICE_DIRS: {missing}"
