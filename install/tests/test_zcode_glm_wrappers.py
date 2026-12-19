"""Wrapper'ы bin/zcode-glm*: изолированный provider_config и AGENTS.md в alternate tree."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _minimal_provider_config(default_model: str) -> dict:
    return {
        "config": {
            "providerConfigRules": {"providerRules": [{"modelId": "wrong"}]},
            "modelConfigRules": {"providerModelRules": []},
            "providerOrder": ["other"],
            "defaultModelSelection": {"modelId": default_model},
        }
    }


def _fake_zcode(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "zcode"
    script.write_text(
        "#!/usr/bin/env sh\n"
        'echo "$ZCODE_DATA_BASE_DIR" > "$ZCODE_DATA_BASE_DIR/.zcode-invoked"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return tmp_path


def _run_wrapper(home: Path, wrapper: str, env_extra: dict | None = None) -> Path:
    fake_bin = _fake_zcode(home / "bin")
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
    }
    if env_extra:
        env.update(env_extra)
    subprocess.run(
        [str(REPO / "bin" / wrapper)],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    )
    if wrapper == "zcode-glm":
        return Path(env.get("ZCODE_GLM_HOME") or home / ".zcode-glm")
    return Path(env.get("ZCODE_GLM_FLASH_HOME") or home / ".zcode-glm-flash")


def _seed_zcode_home(home: Path, wrong_default: str) -> None:
    v2 = home / ".zcode" / "v2"
    v2.mkdir(parents=True)
    (v2 / "provider_config.json").write_text(
        json.dumps(_minimal_provider_config(wrong_default), indent=2),
        encoding="utf-8",
    )
    (home / ".zcode" / "AGENTS.md").write_text("# contour zcode\n", encoding="utf-8")


def test_zcode_glm_pins_glm_53_and_links_agents(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    _seed_zcode_home(home, "GLM-5.3-Flash")
    base = _run_wrapper(home, "zcode-glm")
    cfg = json.loads((base / ".zcode" / "v2" / "provider_config.json").read_text())
    assert cfg["config"]["defaultModelSelection"]["modelId"] == "GLM-5.3"
    agents = base / ".zcode" / "AGENTS.md"
    assert agents.is_symlink() and agents.resolve() == (home / ".zcode" / "AGENTS.md").resolve()


def test_zcode_glm_repins_existing_alternate_config(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    _seed_zcode_home(home, "GLM-5.3-Flash")
    base = home / ".zcode-glm"
    v2 = base / ".zcode" / "v2"
    v2.mkdir(parents=True)
    (v2 / "provider_config.json").write_text(
        json.dumps(_minimal_provider_config("GLM-5.3-Flash"), indent=2),
        encoding="utf-8",
    )
    base = _run_wrapper(home, "zcode-glm")
    cfg = json.loads((base / ".zcode" / "v2" / "provider_config.json").read_text())
    assert cfg["config"]["defaultModelSelection"]["modelId"] == "GLM-5.3"


def test_zcode_glm_flash_requires_agents_in_alternate_tree(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    _seed_zcode_home(home, "GLM-5.3")
    base = _run_wrapper(home, "zcode-glm-flash")
    cfg = json.loads((base / ".zcode" / "v2" / "provider_config.json").read_text())
    assert cfg["config"]["defaultModelSelection"]["modelId"] == "GLM-5.3-Flash"
    agents = base / ".zcode" / "AGENTS.md"
    assert agents.is_symlink() and agents.resolve() == (home / ".zcode" / "AGENTS.md").resolve()


def _run_zcode_glm(home: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(REPO / "bin" / "zcode-glm")],
        env={
            **os.environ,
            "HOME": str(home),
            "PATH": f"{_fake_zcode(home / 'bin')}:{os.environ.get('PATH', '')}",
        },
        capture_output=True,
        text=True,
    )


def test_zcode_glm_refuses_symlinked_alternate_provider_config(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    _seed_zcode_home(home, "ORIGINAL-MODEL")
    source = home / ".zcode" / "v2" / "provider_config.json"
    before = source.read_text()
    alt_v2 = home / ".zcode-glm" / ".zcode" / "v2"
    alt_v2.mkdir(parents=True)
    (alt_v2 / "provider_config.json").symlink_to(source)
    result = _run_zcode_glm(home)
    assert result.returncode != 0
    assert source.read_text() == before
    assert json.loads(before)["config"]["defaultModelSelection"]["modelId"] == "ORIGINAL-MODEL"


def test_zcode_glm_refuses_symlinked_alternate_v2_directory(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    _seed_zcode_home(home, "ORIGINAL-MODEL")
    source = home / ".zcode" / "v2" / "provider_config.json"
    before = source.read_text()
    alt_zcode = home / ".zcode-glm" / ".zcode"
    alt_zcode.parent.mkdir(parents=True)
    alt_zcode.mkdir()
    (alt_zcode / "v2").symlink_to(home / ".zcode" / "v2")
    result = _run_zcode_glm(home)
    assert result.returncode != 0
    assert source.read_text() == before
    assert json.loads(before)["config"]["defaultModelSelection"]["modelId"] == "ORIGINAL-MODEL"


def test_zcode_glm_does_not_mutate_source_when_alternate_is_regular_file(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    _seed_zcode_home(home, "ORIGINAL-MODEL")
    source = home / ".zcode" / "v2" / "provider_config.json"
    before = source.read_bytes()
    _run_wrapper(home, "zcode-glm")
    assert source.read_bytes() == before
