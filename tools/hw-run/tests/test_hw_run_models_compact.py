"""The real roster stays compact; runtime admission is not provider verification."""

import json

import pytest

from test_hw_run import env, plain_env  # noqa: F401
import hw_run

# Потолок короткого списка: 40 до 13.11.2026; +2 строки — hydrogen-agy и orch-argon-agy (41 строка);
# +8 строк 18.11.2026 — совместимые явные ключи прежних id sol и astra после смены latest на 6.2;
# +1 строка 23.11.2026 — явный zai-coding-plan/glm-5.3 у glm-oc после смены latest glm на 5.4;
# +9 строк 30.11.2026 — маршруты codex (sol и astra с прежними id, terra, luna) и claude (opus,
# sonnet, haiku), ADR 0004;
# +7 строк 02.12.2026 — маршруты Wave C agy (gemini-4-neon, gemini-4-carbon, orch-neon-agy,
# orch-carbon-agy, opus-agy, sonnet-agy и совместимый id orch-argon-agy);
# +2 строки 16.12.2026 — Gemini через pi (hydrogen-pi, neon-pi), временно до 09.01.2027.
# +1 строка 22.12.2026 — gpt-6.3-astra у astra-codex, рядом с 6.2 (отрисовка, владелец).
# +2 строки 22.12.2026 — opus 5.5 рядом с 5.6 у opus-claude и opus-cursor.
# +2 строки 23.12.2026 — sonnet 5.5 рядом с 5.6 у sonnet-claude и sonnet-cursor.
# JSON считает только строки моделей (75: с 23.12 плюс hermes и hermes-terra, #1124). Текст — на одну больше: в конце блока идёт строка
# состояния обзора моделей («обзор моделей: …»), это не модель.
MAX_SHORT_JSON_ROWS = 75
MAX_SHORT_TEXT_ROWS = 76


@pytest.mark.parametrize("all_models", [False, True])
@pytest.mark.parametrize("as_json", [False, True])
def test_real_roster_models_are_compact_and_honest(monkeypatch, capsys, tmp_path, all_models, as_json):
    monkeypatch.delenv("HW_RUN_ROSTER", raising=False)
    monkeypatch.delenv("HW_MODEL_REGISTRY", raising=False)
    # состояние обзора/подъёмов — во временном каталоге: живые записи подъёмов владельца
    # (строка «подъёмы версий») не меняли бы потолок строк этого теста
    monkeypatch.delenv("HW_RUN_MODELS_DISCOVERED", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    args = ["models"] + (["--all"] if all_models else []) + (["--json"] if as_json else [])
    assert hw_run.main(args) == 0
    output = capsys.readouterr().out
    assert "--add" not in output and "--enable" not in output
    if as_json:
        rows = json.loads(output)["models"]
        extra = [r for r in rows if r["agent"] == "glm-pi" and r["model"] == "gpt-6.1-terra"]
        if not all_models:
            assert len(rows) <= MAX_SHORT_JSON_ROWS
            assert all(r["in_roster"] for r in rows if r["model"] is not None)
        else:
            assert extra[0]["provider"] == "zai-coding-cn"
            assert "принимается по runtime pi" in extra[0]["status"]
            assert "провайдер агента zai-coding-cn" in extra[0]["status"]
            assert "совместимость не проверена" in extra[0]["status"]
            assert all(r["available"] for r in rows if r["model"] and not r["in_roster"])
        assert bool(extra) == all_models
        assert len([r for r in rows if r["agent"] == "sol"]) == 1
    else:
        lines = output.splitlines()
        if not all_models:
            assert len(lines) <= MAX_SHORT_TEXT_ROWS
        else:
            line = next(line for line in lines if line.startswith("glm-pi | gpt-6.1-terra |"))
            assert "вне списка агента" in line
            assert "провайдер агента zai-coding-cn" in line
            assert "совместимость не проверена" in line
        assert len([line for line in lines if line.startswith("sol |")]) == 1


def test_all_filters_agent_and_refusal_hint_stays_in_roster(env, capsys):
    assert hw_run.main(["models", "--agent", "glm-pi", "--all", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["models"]
    assert rows and all(r["agent"] == "glm-pi" for r in rows)
    with pytest.raises(hw_run.HwRunError) as info:
        hw_run.resolve_plan("glm-pi", "unknown-probe")
    hint = str(info.value).split("доступные модели и уровни: ")[1]
    assert "glm-5.3-flash" in hint
    assert "gpt-6.1-terra" not in hint
