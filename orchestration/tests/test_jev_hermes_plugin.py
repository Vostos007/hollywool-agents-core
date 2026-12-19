"""Тесты плагина Hermes hermes_jev (наряд jev-route-more-clis, п.3/п.4).

Статика: файлы на месте, `__init__.py` ≤ 80 строк, `plugin.yaml` объявляет
ровно `pre_llm_call`. Поведение: `register` подписывает РОВНО одно событие;
подложный `ctx` на первом ходу получает строку при непустом топе; degraded и
повторный ход — молчание (None). Сеть не нужна: подпроцесс хука подменён.
"""
import importlib.util
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PLUGIN = REPO / "orchestration" / "jev" / "hermes_jev"

TOP = {"top": [["graphify", 0.61], ["mcp", 0.20]], "degraded": False, "reason": ""}


def _load():
    spec = importlib.util.spec_from_file_location("hermes_jev_plugin", PLUGIN / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_run(stdout: str, seen: dict):
    def run(argv, **kw):
        seen.update(kw)
        seen["cmd"] = argv

        class P:
            def __init__(self):
                self.returncode = 0 if stdout else 1
                self.stdout = stdout
        return P()
    return run


def test_static_contract():
    text = (PLUGIN / "__init__.py").read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 80, "плагин длиннее 80 строк"
    manifest = (PLUGIN / "plugin.yaml").read_text(encoding="utf-8")
    assert "name: hollywool-jev" in manifest
    assert manifest.count("- pre_llm_call") == 1 and "provides_hooks:" in manifest


def test_register_subscribes_exactly_one_event():
    mod = _load()
    seen = []

    class Ctx:
        def register_hook(self, event, callback):
            seen.append((event, callback))

    mod.register(Ctx())
    assert [event for event, _ in seen] == ["pre_llm_call"], "ровно одно событие"


def test_first_turn_gets_context(monkeypatch):
    mod = _load()
    seen = {}
    monkeypatch.setattr(mod.subprocess, "run", _fake_run(json.dumps({"context": "Jev подсказывает скиллы: graphify, mcp"}), seen))
    out = mod._on_pre_llm_call(user_message="сделай SEO-аудит категории пряжи", is_first_turn=True)
    assert out == {"context": "Jev подсказывает скиллы: graphify, mcp"}
    assert seen["cwd"] == str(mod.AGENTS_HOME)
    assert seen["env"]["JEV_SKILL_DIRS"].endswith(".hermes/skills"), "реестр Hermes"
    assert "orchestration.jev.skill_route_hook" in seen["cmd"]
    payload = json.loads(seen["input"])
    assert payload["hook_event_name"] == "pre_llm_call"
    assert payload["extra"]["user_message"] == "сделай SEO-аудит категории пряжи"


def test_degraded_and_second_turn_silent(monkeypatch):
    mod = _load()
    seen = {}
    monkeypatch.setattr(mod.subprocess, "run", _fake_run("", seen))
    assert mod._on_pre_llm_call(user_message="задача подлиннее двенадцати знаков", is_first_turn=True) is None
    calls_after_first = len(seen)
    assert mod._on_pre_llm_call(user_message="второй ход", is_first_turn=False) is None
    assert len(seen) == calls_after_first, "второй ход не зовёт подпроцесс"
