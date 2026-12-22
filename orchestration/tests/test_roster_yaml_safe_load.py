"""Наряд jev-dispatch-fix: реестр читается стандартным yaml.safe_load.

roster.yaml — данные для внешних инструментов; строки с обратной косой — в
одинарных кавычках (YAML 1.2, §7.3.2 single-quoted style). Тест грузит живой
реестр обоими способами: PyYAML и загрузчиком проекта (install/roster.py) —
записи совпадают поле в поле, proof регэкспа не искажается.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "install"))
from roster import RosterError, parse_roster  # noqa: E402


def _roster_text() -> str:
    return (REPO / "roster.yaml").read_text(encoding="utf-8")


def test_safe_load_passes_and_matches_project_parser():
    """(+): yaml.safe_load проходит; записи совпадают с загрузчиком проекта."""
    data = yaml.safe_load(_roster_text())
    assert isinstance(data, dict) and isinstance(data.get("models"), list)
    by_yaml = {m["id"]: m for m in data["models"]}
    by_parser = {m["id"]: m for m in parse_roster(_roster_text())["models"]}
    assert set(by_yaml) == set(by_parser)
    for mid, model in by_yaml.items():
        assert model == by_parser[mid], mid


def test_regex_proof_is_literal_regex_string():
    """(+): proof с обратной косой — литерал регэкспа в обоих загрузчиках."""
    data = yaml.safe_load(_roster_text())
    entry = [m for m in data["models"] if m["id"] == "zen-deepseek"][0]
    assert entry["proof"] == "DeepSeek V4\\.1 Flash Free"
    parsed = parse_roster(_roster_text())["models"]
    assert [m for m in parsed if m["id"] == "zen-deepseek"][0]["proof"] == entry["proof"]


HW_RUN_BLOCK = """models:
  - id: demo
    can: [worker]
    cost: cheap
    hw_run:
      cli: pi
      provider: openai-codex
      default_model: gpt-6.1-terra
      models:
        gpt-6.1-terra:
          efforts: {low: low, high: high, max: max}
          default_effort: high
        plain-model:
          efforts: {}
  - id: next
    can: [worker]
    cost: cheap
"""


def test_nested_hw_run_block_matches_safe_load():
    """Блок hw_run: вложенный; оба загрузчика читают его одинаково, соседняя запись цела."""
    by_parser = {m["id"]: m for m in parse_roster(HW_RUN_BLOCK)["models"]}
    by_yaml = {m["id"]: m for m in yaml.safe_load(HW_RUN_BLOCK)["models"]}
    assert by_parser == by_yaml
    assert by_parser["demo"]["hw_run"]["models"]["plain-model"]["efforts"] == {}


def test_nested_block_duplicate_key_is_refused():
    import pytest
    from roster import RosterError

    text = HW_RUN_BLOCK.replace("      provider: openai-codex\n", "      provider: a\n      provider: b\n")
    with pytest.raises(RosterError, match="дубликат"):
        parse_roster(text)


def test_nested_block_in_unknown_key_is_still_refused():
    import pytest
    from roster import RosterError

    with pytest.raises(RosterError, match="неизвестные ключи"):
        parse_roster(HW_RUN_BLOCK.replace("    hw_run:", "    other_run:"))


def test_hw_run_must_be_a_block():
    import pytest
    from roster import RosterError

    with pytest.raises(RosterError, match="hw_run должен быть блоком"):
        parse_roster("models:\n  - id: x\n    can: [worker]\n    cost: cheap\n    hw_run: pi\n")


def test_worker_kinds_is_a_list_of_work_kinds():
    """(+)/(-): узкий допуск воркером читается списком; строка и пустой список — ошибка."""
    record = "models:\n  - id: demo\n    can: [reviewer]\n    worker_kinds: {}\n    cost: expensive\n"
    assert parse_roster(record.format("[render]"))["models"][0]["worker_kinds"] == ["render"]
    for wrong in ("render", "[]"):
        with pytest.raises(RosterError, match="worker_kinds"):
            parse_roster(record.format(wrong))
