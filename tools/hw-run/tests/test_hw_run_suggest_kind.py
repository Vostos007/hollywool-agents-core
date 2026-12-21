"""#669: `hw-run suggest --kind` — связка исполнитель+комплект+школа по виду работы и оценкам.

Только офлайн-контракт: ни одного запуска CLI и сети; хранилище — синтетические записи на
временном XDG_STATE_HOME (фикстура env из test_hw_scores), файлы решений не нужны — вердикт
берётся из записи журнала. Имена моделей живут в roster фикстуры, не в коде.
"""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402
from test_hw_scores import ROSTER, env, seed  # noqa: E402, F401

N = hw_scores.KIND_STANDARD_MIN_SAMPLES


def kind_records(kind: str, n: int, kit: str | None = None, school: str | None = None,
                 verdicts: str | None = None, agent: str = "glm-worker",
                 model: str = "glm-5.3-flash", effort: str = "high",
                 base: float | None = None, offset_s: float = 0.0) -> list[dict]:
    """Записи вида работы: run + verdict (source: review) на каждое задание во времени.
    verdicts — строка «a…r» по заданиям по порядку времени (a=accept, r=return);
    base/offset_s задают детерминированные метки времени для нескольких партий."""
    out: list[dict] = []
    task_type = hw_scores.KIND_TASK_TYPE[kind]
    start = base if base is not None else time.time() - (n + 1) * 86_400
    for i in range(n):
        mark = verdicts[i] if verdicts and i < len(verdicts) else "a"
        jid = f"job-{kind}-{i:02d}" + ("b" if offset_s else "")
        ts = start + i * 3600 + offset_s
        fields = {field: value for field, value in (("kit", kit), ("school", school)) if value}
        out.append({"kind": "run", "ts": ts, "job_id": jid, "repo": "proj", "agent": agent,
                    "model": model, "effort": effort, "task_type": task_type, "work_kind": kind,
                    "task_mode": "review" if kind in ("review", "check") else "implementation",
                    "status": "ok", "rc": 0, "effort_match": True,
                    "elapsed_s": 10.0, **fields})
        out.append({"kind": "verdict", "ts": ts, "job_id": jid, "repo": "proj", "agent": agent,
                    "model": model, "effort": effort, "task_type": task_type, "work_kind": kind,
                    "source": "review", "verdict": "accept" if mark == "a" else "return", **fields})
    return out


KITS_REGISTRY = """models:
  glm-5.3-flash:
    runtimes: [pi]
hw_run_kits:
  bare:
    programs: [pi]
    flags:
      pi: [--no-context-files, --no-skills, --no-mcp]
    prompt: [guardrails]
    skills:
      pi: [ponytail]
"""


# --- порог выборки и правило «возвраты не растут» на синтетических оценках ---------------------


def test_kind_standard_threshold_on_synthetic_scores():
    """Стандарт вида — только при достаточной выборке: n ниже порога — значение None."""
    below = kind_records("bugfix", N - 1, kit="bare")
    std = hw_scores.kind_standard(below, "bugfix", "kit")
    assert std["enough"] is False and std["value"] is None and std["n"] == N - 1
    records = kind_records("bugfix", N, kit="bare")
    std = hw_scores.kind_standard(records, "bugfix", "kit")
    assert std["enough"] is True and std["value"] == "bare"


def test_kind_standard_returns_not_growing_rule():
    """«Возвраты не растут»: доля возвратов последнего окна (половина по времени) не выше
    предыдущего; выросла — стандарт не подтверждается."""
    grown = kind_records("bugfix", N, kit="bare", verdicts="aaaaaarrrrrr")
    std = hw_scores.kind_standard(grown, "bugfix", "kit")
    assert std["enough"] is False and std["value"] is None
    improved = kind_records("bugfix", N, kit="bare", verdicts="rrrrrraaaaaa")
    assert hw_scores.kind_standard(improved, "bugfix", "kit")["enough"] is True
    flat = kind_records("bugfix", N, kit="bare", verdicts="a" * N)
    assert hw_scores.kind_standard(flat, "bugfix", "kit")["enough"] is True


def test_kind_standard_picks_best_measured_value():
    """Среди измеренных значений — лучшая по доле принятых. Окна возвратов считаются по
    всей выборке вида, поэтому партии перемешаны по времени (offset_s) и возвраты
    распределены поровну: правило «возвраты не растут» выполняется."""
    base = 1_000_000_000.0
    records = kind_records("bugfix", N, kit="bare", base=base)  # принято 100%
    records += kind_records("bugfix", N, kit="full", base=base, offset_s=1800.0,
                            verdicts="araaraaraa" + "aa",  # принято 80%, возвраты в обоих окнах
                            agent="deepseek-worker", model="deepseek-flash")
    std = hw_scores.kind_standard(records, "bugfix", "kit")
    assert std["enough"] is True and std["value"] == "bare"


def test_kind_standard_threshold_counts_only_the_value_itself():
    """Порог и окна — по выборке самого значения: девять оценок full (возврат в первом окне)
    и одна удачная bare не делают bare стандартом и не показывают n=10 (заметка Codex #669)."""
    base = 1_000_000_000.0
    records = kind_records("bugfix", N - 1, kit="full", base=base, verdicts="r" + "a" * (N - 2))
    records += kind_records("bugfix", 1, kit="bare", base=base, offset_s=1800.0)
    std = hw_scores.kind_standard(records, "bugfix", "kit")
    assert std["enough"] is False and std["value"] is None and std["n"] == 1


def test_kind_standard_counts_review_kinds_in_review_mode():
    """review и check идут только в режиме review: их оценки считаются, а записи с
    чужим режимом — нет (заметка Codex #669)."""
    for kind in ("review", "check"):
        records = kind_records(kind, N, school="matt")
        assert all(r["task_mode"] == "review" for r in records if r["kind"] == "run")
        std = hw_scores.kind_standard(records, kind, "school")
        assert std["enough"] is True and std["value"] == "matt", kind
        for r in records:
            r["task_mode"] = "implementation"
        assert hw_scores.kind_standard(records, kind, "school")["n"] == 0, kind


def test_small_sample_is_reported_before_growing_returns(env, capsys):
    """Две оценки «принято», затем «возврат»: причина — малая выборка, а не рост возвратов
    (заметка Codex #669, круг 2)."""
    seed(env, kind_records("bugfix", 2, kit="bare", school="matt", verdicts="ar"))
    assert hw_run.main(["suggest", "--kind", "bugfix"]) == 0
    out = capsys.readouterr().out
    assert "мало данных (n=2 < " in out and "доля возвратов растёт" not in out


def test_suggest_kind_survives_unreadable_decision_file(env, capsys, monkeypatch, tmp_path):
    """#754, круг 3: битый файл решения у обычного запуска с записанным комплектом не роняет
    suggest --kind: записи этого задания отфильтрованы в единой точке входа (calc_records),
    стандарт вида считается без него."""
    registry = tmp_path / "kits-models.yaml"
    registry.write_text(KITS_REGISTRY, encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry))
    hw_scores.scores_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    seed(env, kind_records("bugfix", N, kit="bare", school="matt", verdicts="a" * N))
    record = {"kind": "run", "job_id": "job-bugfix-bad", "repo": "proj",
              "agent": "glm-worker", "model": "glm-5.3-flash", "effort": "high",
              "task_type": "code", "work_kind": "bugfix", "task_mode": "implementation",
              "status": "ok", "rc": 0, "effort_match": True, "elapsed_s": 10.0, "kit": "full"}
    seed(env, [record, {**record, "kind": "verdict", "source": "review", "verdict": "accept"}])
    hw_scores.decision_path("job-bugfix-bad").write_text("{битый demo json", encoding="utf-8")
    assert hw_run.main(["suggest", "--kind", "bugfix"]) == 0
    out = capsys.readouterr().out
    assert "комплект=bare" in out and "школа=matt" in out


# --- CLI: связка и объяснения -----------------------------------------------------------------


def test_suggest_kind_returns_bundle_with_explanations(env, capsys, monkeypatch, tmp_path):
    """Достаточная выборка: связка исполнителя + измеренные комплект и школа с объяснением."""
    registry = tmp_path / "kits-models.yaml"
    registry.write_text(KITS_REGISTRY, encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry))
    seed(env, kind_records("bugfix", N, kit="bare", school="matt", verdicts="aaraaaaaaa"))
    assert hw_run.main(["suggest", "--kind", "bugfix"]) == 0
    out = capsys.readouterr().out
    assert "агент=glm-worker" in out
    assert "комплект=bare" in out and "школа=matt" in out
    assert "исполнитель:" in out and "комплект:" in out and "школа:" in out
    assert "возвраты не растут" in out and "стандарт вида bugfix" in out
    assert "мало данных" not in out


def test_suggest_kind_small_sample_marks_and_full_kit(env, capsys):
    """Малая выборка: явная пометка и безопасный вариант — полный комплект, школа по умолчанию."""
    seed(env, kind_records("bugfix", 3, kit="bare", school="matt"))
    assert hw_run.main(["suggest", "--kind", "bugfix"]) == 0
    out = capsys.readouterr().out
    assert "комплект=full" in out and "школа=ecc" in out
    assert "мало данных" in out and "n=3 < " in out and "безопасный вариант" in out


def test_suggest_kind_growing_returns_falls_back_to_full(env, capsys):
    """Выборка достаточная, но доля возвратов растёт: полный комплект с объяснением."""
    seed(env, kind_records("bugfix", N, kit="bare", school="matt", verdicts="aaaaaarrrrrr"))
    assert hw_run.main(["suggest", "--kind", "bugfix"]) == 0
    out = capsys.readouterr().out
    assert "комплект=full" in out
    assert "доля возвратов растёт" in out and "безопасный вариант" in out


def test_suggest_kind_respects_kit_availability(env, capsys):
    """Измеренный стандарт недоступен программе исполнителя — советуется полный, не чужой комплект."""
    seed(env, kind_records("bugfix", N, kit="bare", school="matt"))
    assert hw_run.main(["suggest", "--kind", "bugfix"]) == 0  # в реестре env нет hw_run_kits
    assert "комплект=full" in capsys.readouterr().out


def test_suggest_kind_json(env, capsys, monkeypatch, tmp_path):
    registry = tmp_path / "kits-models.yaml"
    registry.write_text(KITS_REGISTRY, encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry))
    seed(env, kind_records("bugfix", N, kit="bare", school="matt"))
    assert hw_run.main(["suggest", "--kind", "bugfix", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["kind"] == "bugfix" and data["task_type"] == "code"
    assert data["kit"] == "bare" and data["kit_enough"] is True
    assert data["school"] == "matt" and data["school_enough"] is True
    assert data["low_data"] is False
    assert data["agent"] and data["model"] and "оценка" in data["executor_reason"]


def test_suggest_kind_accepts_every_work_kind(env, capsys, monkeypatch, tmp_path):
    """Десять видов #662 принимаются; пустое хранилище — пометка и безопасный вариант.
    review/large в roster фикстуры нет — для этого теста он дополняется своими лестницами."""
    roster = tmp_path / "all-kinds-roster.yaml"
    roster.write_text(
        ROSTER.replace("check: [glm-5.3-flash, gpt-6.1-terra]",
                       "check: [glm-5.3-flash, gpt-6.1-terra]\n"
                       "    review: [gpt-6.1-terra]\n"
                       "    large: [glm-5.3-flash, deepseek-flash, gpt-6.1-terra]"),
        encoding="utf-8",
    )
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    for kind in hw_scores.WORK_KINDS:
        assert hw_run.main(["suggest", "--kind", kind]) == 0
        out = capsys.readouterr().out
        assert "комплект=full" in out and "мало данных" in out, kind


def test_suggest_kind_refuses_bad_flag_combinations(env, capsys):
    """--kind и --task-type вместе — отказ; ни того ни другого — отказ; --json без --kind — отказ."""
    assert hw_run.main(["suggest"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "refused"
    assert hw_run.main(["suggest", "--kind", "bugfix", "--task-type", "code"]) == 2
    capsys.readouterr()
    assert hw_run.main(["suggest", "--json", "--task-type", "code"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "refused"


def test_suggest_kind_starts_nothing(env, capsys, monkeypatch):
    """Критерий 3: подсказка ничего не запускает — ни один subprocess не вызывается."""
    seed(env, kind_records("bugfix", N, kit="bare", school="matt"))

    def forbidden(*args, **kwargs):
        raise AssertionError("suggest --kind запустил subprocess")

    for name in ("run", "Popen", "check_output", "check_call", "call"):
        monkeypatch.setattr(subprocess, name, forbidden)
    assert hw_run.main(["suggest", "--kind", "bugfix"]) == 0
