"""Preserve the deployed project-name contract independently of portable fixtures."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import memmigrate  # noqa: E402


def test_private_project_prefix():
    assert memmigrate.DEV_PREFIX == "-var-lib-orca-Dev-"
    assert memmigrate.project_name("-var-lib-orca-Dev--shopware-repository") == "shopware-repository"
