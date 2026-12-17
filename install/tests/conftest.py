import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


import pytest


@pytest.fixture(autouse=True)
def _no_codex_home(monkeypatch):
    """P1 (Opus): codex_root читает $CODEX_HOME мимо tmp_path - на машине с заданной переменной
    гейт писал бы в живой каталог Codex. В тестах переменной нет."""
    monkeypatch.delenv("CODEX_HOME", raising=False)
