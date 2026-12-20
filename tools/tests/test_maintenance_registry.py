"""Integration with the private duty registry, outside the portable memory package."""
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "config" / "regular-duties.yaml"


def test_registry_duty():
    sys.path.insert(0, str(ROOT / "tools" / "hw-run"))
    import hw_duties  # noqa: E402

    registry = hw_duties.load_registry(REGISTRY)
    duty = next(d for d in registry["duties"] if d["name"] == "gbrain-maintain")
    assert duty["every_s"] == 7 * 86400
    assert duty["command"] == ["python3", "tools/memory/gbrain_maintain.py"]
    assert duty["expect_rc"] == 0
    assert duty["timeout_s"] == 1800.0
    assert duty["prod"] is False


def test_default_command_calls_gbrain_binary_in_container():
    """Живой прогон 27.11: префикс без /app/bin/gbrain запускал `maintain` как программу
    внутри контейнера (код 127). Умолчание обязано звать сам gbrain."""
    sys.path.insert(0, str(ROOT / "tools" / "memory"))
    try:
        import gbrain_maintain
    finally:
        sys.path.pop(0)
    import shlex
    argv = shlex.split(gbrain_maintain.DEFAULT_CMD) + list(gbrain_maintain.MAINTAIN_ARGS)
    exec_at = argv.index("exec")
    assert argv[exec_at + 1] == "gbrain"  # контейнер
    assert argv[exec_at + 2].endswith("/gbrain")  # программа в контейнере
    assert argv[-3:] == ["maintain", "--safe", "--json"]
