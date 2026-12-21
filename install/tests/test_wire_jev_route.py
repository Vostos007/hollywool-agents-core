import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "wire_jev_route.py"


def _run(home, *extra):
    return subprocess.run([sys.executable, str(SCRIPT), "--home", str(home), *extra],
                          capture_output=True, text=True, check=True).stdout


def _count(path):
    data = json.loads(path.read_text())
    return sum(1 for g in data["hooks"]["UserPromptSubmit"] for h in g["hooks"]
               if "skill_route_hook.py" in h["command"])


def _count_agy(path):
    data = json.loads(path.read_text())
    group = data.get("jev-route", {})
    return sum(1 for h in group.get("PreInvocation", [])
               if "skill_route_hook.py" in h.get("command", ""))


def test_wires_all_three_once_and_is_idempotent(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps(
        {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo x"}]}]}}))
    _run(tmp_path)
    _run(tmp_path)
    for p in [tmp_path / ".claude" / "settings.json", tmp_path / ".codex" / "hooks.json",
              tmp_path / ".grok" / "hooks" / "jev-route.json"]:
        assert _count(p) == 1, p
    # чужая запись Claude сохранена
    data = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    assert any(h["command"] == "echo x" for g in data["hooks"]["UserPromptSubmit"] for h in g["hooks"])


def test_restore_removes_only_our_entry(tmp_path):
    _run(tmp_path)
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps(
        {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo x"}]}]}}))
    _run(tmp_path)
    out = _run(tmp_path, "--restore")
    assert out.count("снято") == 5, "пять целей: Claude, Codex, grok, agy, hermes"
    data = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    assert _count(tmp_path / ".claude" / "settings.json") == 0
    assert any(h["command"] == "echo x" for g in data["hooks"]["UserPromptSubmit"] for h in g["hooks"])


def test_agy_target_wires_preinvocation_and_keeps_orca_group(tmp_path):
    """(+agy) в ~/.gemini/config/hooks.json появляется группа jev-route с
    PreInvocation-хуком под JEV_HOOK_FORMAT=antigravity; группа orca-status
    не тронута; повторный запуск идемпотентен."""
    agy = tmp_path / ".gemini" / "config" / "hooks.json"
    agy.parent.mkdir(parents=True)
    agy.write_text(json.dumps({"orca-status": {
        "PreInvocation": [{"type": "command", "command": "echo orca", "timeout": 10}]}}))
    _run(tmp_path)
    _run(tmp_path)
    assert _count_agy(agy) == 1
    data = json.loads(agy.read_text())
    entry = data["jev-route"]["PreInvocation"][0]
    assert entry["type"] == "command" and entry["command"].startswith("JEV_HOOK_FORMAT=antigravity")
    assert "skill_route_hook.py" in entry["command"] and entry["timeout"] == 10
    assert data["orca-status"]["PreInvocation"][0]["command"] == "echo orca", "чужая группа цела"


def test_agy_restore_removes_group_and_leaves_file_usable(tmp_path):
    """(+agy) --restore снимает только jev-route; файл без наших записей
    остаётся валидным JSON с чужой группой (или создаётся заново без неё)."""
    _run(tmp_path)
    agy = tmp_path / ".gemini" / "config" / "hooks.json"
    assert _count_agy(agy) == 1
    out = _run(tmp_path, "--restore")
    assert out.count("снято") == 5
    data = json.loads(agy.read_text())
    assert "jev-route" not in data and data == {}, \
        "файл agy остаётся валидным, наша группа снята целиком"


def test_hermes_plugin_enabled_and_restored(tmp_path):
    """(+hermes) имя hollywool-jev встаёт в plugins.enabled существующего
    config.yaml; идемпотентно; --restore возвращает файл байт-в-байт."""
    cfg = tmp_path / ".hermes" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    original = ("agent:\n  default: some-model\nplugins:\n  enabled:\n"
                "    - orca-status\n  disabled: []\n")
    cfg.write_text(original, encoding="utf-8")
    _run(tmp_path)
    _run(tmp_path)
    text = cfg.read_text(encoding="utf-8")
    assert text.count("    - hollywool-jev\n") == 1, text
    assert "    - orca-status\n" in text and "  disabled: []" in text, "чужие ключи целы"
    out = _run(tmp_path, "--restore")
    assert out.count("снято") == 5, "пять целей: Claude, Codex, grok, agy, hermes"
    assert cfg.read_text(encoding="utf-8") == original


def test_hermes_plugin_block_when_no_plugins(tmp_path):
    """(+hermes) в config.yaml без раздела plugins: добавляется маркерный блок
    plugins.enabled; --restore возвращает файл байт-в-байт."""
    cfg = tmp_path / ".hermes" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    original = "agent:\n  default: some-model\n"
    cfg.write_text(original, encoding="utf-8")
    _run(tmp_path)
    text = cfg.read_text(encoding="utf-8")
    assert text.count("hollywool-jev-route begin") == 1 and "- hollywool-jev" in text
    assert text.startswith("agent:"), "чужое начало файла не тронуто"
    out = _run(tmp_path, "--restore")
    assert out.count("снято") == 5
    assert cfg.read_text(encoding="utf-8") == original


def test_hermes_refuses_plugins_without_enabled(tmp_path):
    """(-hermes) чужой plugins: без enabled: — блок не вставляется."""
    cfg = tmp_path / ".hermes" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("plugins:\n  disabled: []\n", encoding="utf-8")
    out = _run(tmp_path)
    assert "REFUSE" in out and "hollywool-jev" not in cfg.read_text(encoding="utf-8")
