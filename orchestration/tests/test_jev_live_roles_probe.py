"""CLI live_roles_probe (jev-fit): JSON без секретов; rc=0 только при трёх живых вызовах."""
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

_FAKE_HW_SECRETS = """#!/bin/sh
# Тестовая обёртка: не Infisical, только export ключей и exec после «--».
while [ $# -gt 0 ]; do
  if [ "$1" = "--" ]; then
    shift
    break
  fi
  shift
done
export PI_TYPESAFE_API_KEY=probe-fake-typesafe-value-only
export OPENROUTER_API_KEY=probe-fake-openrouter-value-only
exec "$@"
"""


def _probe_env(tmp_path: Path) -> dict[str, str]:
    """PATH с исполняемым hw-secrets: на раннере часто есть неисполняемый бинарник."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    wrapper = bindir / "hw-secrets"
    wrapper.write_text(_FAKE_HW_SECRETS, encoding="utf-8")
    wrapper.chmod(0o755)
    path = bindir.as_posix() + os.pathsep + os.environ.get("PATH", os.defpath)
    return {**os.environ, "PYTHONPATH": str(REPO), "PATH": path}


def test_live_roles_probe_writes_json_without_secrets(tmp_path):
    out = tmp_path / "probe.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "orchestration.jev.live_roles_probe",
            "--out",
            str(out),
        ],
        cwd=REPO,
        env=_probe_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    blob = proc.stdout + proc.stderr
    if out.is_file():
        blob += out.read_text(encoding="utf-8")
    assert "PI_TYPESAFE_API_KEY" not in blob and "OPENROUTER_API_KEY" not in blob
    assert out.is_file(), proc.stderr
    rows = json.loads(out.read_text(encoding="utf-8"))
    assert len(rows) == 3
    for row in rows:
        assert "entry" in row and "argv" in row
    # Без hw-secrets живые вызовы не проходят — не требуем rc=0 в CI.
    if proc.returncode == 0:
        assert all(r.get("model") for r in rows)
