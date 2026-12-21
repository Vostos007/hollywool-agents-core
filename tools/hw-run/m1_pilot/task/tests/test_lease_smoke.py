"""Смоук-тест: read_lease читает валидный файл аренды."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lease  # noqa: E402


def test_read_lease_reads_valid_file(tmp_path):
    path = tmp_path / "lease.json"
    path.write_text(
        json.dumps({"holder": "pilot-holder", "expires_at": 2000.0}),
        encoding="utf-8",
    )
    assert lease.read_lease(path) == {"holder": "pilot-holder", "expires_at": 2000.0}
