"""Выбор скилла, не совет (наряд agents-jev-skill-select): три исхода хука по
топ-1 вероятности, колпачок тела, never_select, журнал выборов и --stats.

Всё на подложном _route_top и временном реестре SKILL.md — без живой сети.
"""
import io
import json
import sys

from orchestration import state_paths as lane_state
from orchestration.jev import rules, skill_route, skill_route_hook


def _skill_tree(tmp_path, files):
    """Временный реестр: {имя: текст SKILL.md}."""
    base = tmp_path / "skills"
    for name, body in files.items():
        d = base / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(body, encoding="utf-8")
    return str(base)


def _patch_top(monkeypatch, top):
    monkeypatch.setattr(skill_route_hook, "_route_top",
                        lambda *args, **kwargs: [list(item) for item in top])


ALPHA_MD = ("---\nname: alpha\ndescription: чинит расчёт маржи в сервисе цен\n---\n\n"
            "# alpha\n\nтело скилла\n")


def test_select_band_loads_skill_body_and_logs(monkeypatch, tmp_path):
    """(+) (a) p ≥ SELECT: тело SKILL.md с шапкой + ряд в журнале без текста."""
    registry = _skill_tree(tmp_path, {"alpha": ALPHA_MD})
    _patch_top(monkeypatch, [["alpha", 0.90]])
    monkeypatch.setenv("LANE_STATE_HOME", str(tmp_path / "state"))
    text = skill_route_hook.route_hint("почини расчёт маржи в сервисе цен",
                                       registry=registry, cli="claude-code")
    assert text.startswith("Jev выбрал скилл alpha (p=0.90) — применяй его сейчас:\n")
    assert "тело скилла" in text
    rows = (lane_state.project_dir(skill_route_hook.AGENTS_HOME)
            / "skill_selections.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1
    row = json.loads(rows[0])
    assert row["skill"] == "alpha" and row["p"] == 0.9 and row["cli"] == "claude-code"
    assert len(row["prompt_sha256"]) == 64 and "маржи" not in rows[0]


def test_hint_band_is_one_line_with_description(monkeypatch, tmp_path):
    """(+) (b) HINT ≤ p < SELECT: одна строка с первой строкой описания."""
    registry = _skill_tree(tmp_path, {"alpha": ALPHA_MD})
    _patch_top(monkeypatch, [["alpha", 0.50]])
    monkeypatch.setenv("LANE_STATE_HOME", str(tmp_path / "state"))
    text = skill_route_hook.route_hint("почини расчёт маржи", registry=registry)
    assert text == ("Jev советует скилл alpha (p=0.50): загрузи его инструментом "
                    "Skill, если задача о чинит расчёт маржи в сервисе цен")


def test_confirmed_low_p_winner_is_hinted(monkeypatch, tmp_path):
    """(+) route() подтвердил победителя (top непуст): совет даже при p < HINT —
    порог по p в хуке не гейтит подтверждённый маршрут (review P1)."""
    registry = _skill_tree(tmp_path, {"alpha": ALPHA_MD})
    _patch_top(monkeypatch, [["alpha", 0.10]])
    text = skill_route_hook.route_hint("почини расчёт", registry=registry)
    assert text is not None and text.startswith("Jev советует скилл alpha (p=0.10)")


def test_body_cap_truncates_with_path(monkeypatch, tmp_path):
    """(+) тело длиннее 12000 — первые 12000 + пометка с путём."""
    long_md = "---\nname: big\ndescription: большой скилл\n---\n\n" + "x" * 13000
    registry = _skill_tree(tmp_path, {"big": long_md})
    _patch_top(monkeypatch, [["big", 0.95]])
    monkeypatch.setenv("LANE_STATE_HOME", str(tmp_path / "state"))
    text = skill_route_hook.route_hint("сделай большое дело", registry=registry)
    assert text.startswith("Jev выбрал скилл big (p=0.95) — применяй его сейчас:\n")
    assert "(обрезано: открой файл " in text and "SKILL.md)" in text
    # "x" считается только в теле до пометки: путь файла в пометке (TMPDIR раннера CI) сам может содержать "x".
    body_part = text.split("(обрезано: открой файл ")[0]
    assert body_part.count("x") == 12000 - len("---\nname: big\ndescription: большой скилл\n---\n\n")


def test_never_select_name_falls_back_to_hint(monkeypatch, tmp_path):
    """(+) task-observer при p=0.99 — совет, не тело; мутация списка красит."""
    registry = _skill_tree(tmp_path, {"task-observer": ALPHA_MD})
    _patch_top(monkeypatch, [["task-observer", 0.99]])
    monkeypatch.setenv("LANE_STATE_HOME", str(tmp_path / "state"))
    text = skill_route_hook.route_hint("посмотри за выполнением", registry=registry)
    assert text.startswith("Jev советует скилл task-observer (p=0.99):")
    assert "тело скилла" not in text


def test_frontmatter_flag_falls_back_to_hint(monkeypatch, tmp_path):
    """(+) disable-model-invocation:true при p=0.99 — совет, не тело."""
    flagged = ("---\nname: quiet\ndescription: тихий скилл\ndisable-model-invocation: true\n---\n\n"
               "секретное тело\n")
    registry = _skill_tree(tmp_path, {"quiet": flagged})
    _patch_top(monkeypatch, [["quiet", 0.99]])
    monkeypatch.setenv("LANE_STATE_HOME", str(tmp_path / "state"))
    text = skill_route_hook.route_hint("сделай тихо", registry=registry)
    assert text.startswith("Jev советует скилл quiet (p=0.99):")
    assert "секретное тело" not in text


def test_unreadable_skill_md_falls_back_to_hint(monkeypatch, tmp_path):
    """(+) SKILL.md нет в реестре при p=0.99 — совет с именем вместо описания."""
    registry = _skill_tree(tmp_path, {"alpha": ALPHA_MD})
    _patch_top(monkeypatch, [["ghost", 0.99]])
    text = skill_route_hook.route_hint("сделай призрачное", registry=registry)
    assert text == ("Jev советует скилл ghost (p=0.99): загрузи его инструментом "
                    "Skill, если задача о ghost")


def test_main_select_band_plain_and_agy_envelope(monkeypatch, tmp_path, capsys):
    """(+) main: (a) голой строкой и в injectSteps для agy."""
    registry = _skill_tree(tmp_path, {"alpha": ALPHA_MD})
    _patch_top(monkeypatch, [["alpha", 0.90]])
    monkeypatch.setenv("LANE_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("JEV_SKILL_DIRS", registry)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"prompt": "почини расчёт маржи"})))
    monkeypatch.delenv("JEV_HOOK_FORMAT", raising=False)
    assert skill_route_hook.main() == 0
    out = capsys.readouterr().out
    assert out.startswith("Jev выбрал скилл alpha (p=0.90) — применяй его сейчас:")

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"prompt": "почини расчёт маржи"})))
    monkeypatch.setenv("JEV_HOOK_FORMAT", "antigravity")
    assert skill_route_hook.main() == 0
    data = json.loads(capsys.readouterr().out.strip())
    assert data["injectSteps"][0]["systemMessage"]["systemMessage"].startswith(
        "Jev выбрал скилл alpha (p=0.90)")


def test_stats_counts_last_seven_days_only(monkeypatch, tmp_path, capsys):
    """(+) --stats: выборы по скиллам за 7 дней; старые ряды не входят."""
    from datetime import datetime, timedelta, timezone
    monkeypatch.setenv("LANE_STATE_HOME", str(tmp_path / "state"))
    log = skill_route._selections_log()
    now = datetime.now(timezone.utc)
    rows = [
        {"ts": (now - timedelta(days=1)).isoformat(), "cli": "claude-code",
         "skill": "alpha", "p": 0.9, "prompt_sha256": "a" * 64},
        {"ts": (now - timedelta(days=2)).isoformat(), "cli": "agy",
         "skill": "alpha", "p": 0.8, "prompt_sha256": "b" * 64},
        {"ts": (now - timedelta(days=3)).isoformat(), "cli": "claude-code",
         "skill": "beta", "p": 0.95, "prompt_sha256": "c" * 64},
        {"ts": (now - timedelta(days=30)).isoformat(), "cli": "claude-code",
         "skill": "old", "p": 0.99, "prompt_sha256": "d" * 64},
        "не json",
    ]
    log.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows),
                   encoding="utf-8")
    assert skill_route.main(["--stats"]) == 0
    out = capsys.readouterr().out
    assert "alpha: 2" in out and "beta: 1" in out and "old" not in out
    assert "всего: 3 за 7 дней" in out


