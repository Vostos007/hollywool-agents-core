"""Launch strings and a synthetic codex cache: no network or real home reads."""
import ast
import json
import os
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import models_stale as live


NOW = 1_800_000_000


BAD_STATE = "модели: проверка устаревания не прочитана (неверный формат)"


def write_state(path, families, **kwargs):
    return live.write_stale_json(path, families, **kwargs)


def dated_lines(path):
    prefix = f"модели (проверка {json.loads(path.read_text())['checked_at'][:10]}): "
    lines = live.block_lines(path)
    assert lines and all(line.startswith(prefix) for line in lines)
    return [line.removeprefix(prefix) for line in lines]


# Выдуманные семейства и выдуманные каталоги: имён реальных моделей и программ
# в тестах устаревания нет, сети и списков моделей тесты не запускают.
FAMILIES = """
families:
  wig:
    latest: wig-6
    recipes:
      pi:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: low, high: high}
            default_effort: high
      opencode2:
        default_model: 'acme/{latest}'
        models:
          'acme/{latest}':
            efforts: {low: low, high: high}
            default_effort: high
    speeds: [fast]
  zap:
    latest: zap-2.5
    recipes:
      cursor-agent:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: '{latest}-low', high: '{latest}-high'}
            default_effort: high
  dup:
    latest: dup-5-5
    recipes:
      agy:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {}
  alias:
    latest: auto
    recipes:
      cursor-agent:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {}
"""


def recipe_admission(entry, block):
    if block is None:
        return None
    return {"cli": block["cli"], "provider": block.get("provider") or "", "id": live._default_catalog_id(block)}


@pytest.fixture(autouse=True)
def admit_by_recipe(monkeypatch):
    # синтетические семейства не известны hw_run: допуск = рецепт; настоящий допуск — отдельные тесты
    monkeypatch.setattr(live, "hw_run_catalog_id", recipe_admission)


@pytest.fixture
def fake_registry(tmp_path, monkeypatch):
    path = tmp_path / "models.yaml"
    path.write_text(FAMILIES, encoding="utf-8")
    monkeypatch.setattr(live, "ROOT", tmp_path)
    return path


def agent(fid: str, family: str, cli: str, provider: str | None = None) -> dict:
    block = {"family": family, "cli": cli}
    if provider:
        block["provider"] = provider
    return {"id": fid, "hw_run": block}


def by_family(entries, catalogs):
    return {row["family"]: row for row in live.stale_report(entries, catalogs)}


def fresh_wig():
    row = live._triple_row("pi", "acme", "acme/wig-6", {"pi": {"acme/wig-6"}})
    return {"family": "wig", "rows": [row]}


def cache_payload(**updates):
    return {"fetched_at": datetime.fromtimestamp(NOW, timezone.utc).isoformat(),
            "client_version": "1.2.3", "models": [{"slug": "wig-6"}, {"slug": "wig-6.10"}],
            **updates}


def test_codex_cache_fresh_uses_only_slugs_and_metadata(tmp_path):
    path = tmp_path / "models_cache.json"
    path.write_text(json.dumps(cache_payload()))
    ids, meta = live.read_codex_cache(path, "1.2.3", now=NOW)
    assert ids == {"wig-6", "wig-6.10"}
    assert meta == {"fetched_at": cache_payload()["fetched_at"], "client_version": "1.2.3",
                    "installed_version": "1.2.3"}


@pytest.mark.parametrize("updates", [
    {"fetched_at": "2000-01-01T00:00:00Z"}, {"fetched_at": None},
    {"fetched_at": "nonsense"}, {"fetched_at": "2026-11-18"},
    {"fetched_at": "2999-01-01T00:00:00Z"}, {"models": []},
    {"models": {}}, {"models": [None]}, {"models": [{"slug": 7}]},
    {"models": [{"id": "wig-6"}]}, {"client_version": []},
])
def test_codex_cache_bad_or_old_is_unread(tmp_path, updates):
    path = tmp_path / "models_cache.json"
    path.write_text(json.dumps(cache_payload(**updates)))
    ids, meta = live.read_codex_cache(path, "1.2.3", now=NOW)
    assert ids is None and meta["reason"]


def test_codex_cache_rejects_invalid_client_version(tmp_path):
    path = tmp_path / "models_cache.json"
    path.write_text(json.dumps(cache_payload(client_version="1.2.3-alpha")))
    ids, meta = live.read_codex_cache(path, "1.2.3", now=NOW)
    assert ids is None and meta["reason"] == "ValueError"


@pytest.mark.parametrize("depth", [100, 10000])
def test_codex_cache_rejects_deep_json(tmp_path, depth):
    path = tmp_path / "models_cache.json"
    path.write_text(json.dumps(cache_payload())[:-1] + ',"ignored":' + "["*depth + "0" + "]"*depth + "}")
    ids, meta = live.read_codex_cache(path, "1.2.3", now=NOW)
    assert ids is None and meta["reason"] == "RecursionError"


@pytest.mark.parametrize("mid", ["x" * 129, "wig-" + "9" * 5000, "wig-1234567890", "wig-1.2.3.4.5.6.7"],
                         ids=["long-id", "long-numeric-slug", "long-component", "too-many-components"])
def test_oversized_ids_or_versions_are_unknown(mid):
    row, = live.lane_report([{"id": "a", "launch": f"codex -m {mid}"}], {"codex": {mid}})
    assert row["status"] == "unknown" and row["reason"] == "ambiguous_version"


def test_invalid_candidate_for_same_line_prevents_fresh():
    row, = live.lane_report([{"id": "a", "launch": "codex -m wig-6"}],
                            {"codex": {"wig-6", "wig-" + "9"*5000}})
    assert row["status"] == "unknown" and row["reason"] == "ambiguous_version"


def test_launch_parser_stops_at_double_dash():
    catalogs = {"codex": {"wig-6"}}
    entries = [{"id": "a", "launch": "codex -- --model wig-6"},
               {"id": "b", "launch": "codex -m wig-6 -- --model wig-7"}]
    first, second = live.lane_report(entries, catalogs)
    assert (first["status"], first["reason"]) == ("unknown", "model_missing")
    assert second["status"] == "fresh"


@pytest.mark.parametrize("installed", ["1.2.4", "1.2.03", "1.2.3 "])
def test_codex_cache_client_mismatch_never_fresh(tmp_path, installed):
    path = tmp_path / "models_cache.json"
    path.write_text(json.dumps(cache_payload()))
    ids, meta = live.read_codex_cache(path, installed, now=NOW)
    assert ids is None and meta["reason"] == "cache_client_mismatch"
    assert meta["installed_version"] == installed
    rows = live.lane_report([{"id": "a", "launch": "codex -m wig-6"}],
                            {} if ids is None else {"codex": ids}, catalog_metadata={"codex": meta})
    assert rows[0]["status"] == "unknown" and rows[0]["reason"] == "catalog_unread"
    assert rows[0]["catalog_reason"] == "cache_client_mismatch"


def test_codex_cache_old_keeps_metadata(tmp_path):
    path = tmp_path / "models_cache.json"
    payload = cache_payload(fetched_at="2000-01-01T00:00:00Z")
    path.write_text(json.dumps(payload))
    ids, meta = live.read_codex_cache(path, "1.2.3", now=NOW)
    assert ids is None
    assert meta["fetched_at"] == payload["fetched_at"] and meta["client_version"] == "1.2.3"
    assert meta["reason"] == "cache_date_expired"


@pytest.mark.parametrize("kind", ["missing", "symlink", "broken", "no_date", "large", "directory", "fifo"])
def test_codex_cache_file_boundary(tmp_path, kind):
    path = tmp_path / "models_cache.json"
    if kind == "symlink":
        other = tmp_path / "other.json"
        other.write_text(json.dumps(cache_payload()))
        path.symlink_to(other)
    elif kind == "broken":
        path.write_text("{broken")
    elif kind == "no_date":
        payload = cache_payload()
        del payload["fetched_at"]
        path.write_text(json.dumps(payload))
    elif kind == "large":
        path.write_bytes(b" " * (live.CODEX_CACHE_MAX_BYTES + 1))
    elif kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    ids, meta = live.read_codex_cache(path, "1.2.3", now=NOW)
    assert ids is None and meta["reason"]


@pytest.mark.parametrize("launch,catalogs,cli", [
    ("pi --provider acme --model wig-6", {"pi": {"acme/wig-6", "acme/wig-6.1"}}, "pi"),
    ("codex -m 'wig-6'", {"codex": {"wig-6", "wig-6.1"}}, "codex"),
    ("opencode2 --model acme/wig-6", {"opencode2": {"acme/wig-6", "acme/wig-6.1"}}, "opencode2"),
    ("codex --model=wig-6", {"codex": {"wig-6", "wig-6.1"}}, "codex"),
])
def test_lane_stale(launch, catalogs, cli):
    row, = live.lane_report([{"id": "lane-a", "launch": launch}], catalogs)
    assert row["lane"] == "lane-a" and row["cli"] == cli
    assert row["status"] == "stale" and row["recorded"] == "6" and row["newer"] == "6.1"


@pytest.mark.parametrize("cli", ["cursor-agent", "agy"])
@pytest.mark.parametrize("mid,catalog,status", [
    ("wig-6", {"wig-6", "wig-7"}, "stale"),
    ("wig-6", {"wig-6"}, "fresh"),
    ("wig-5-5", {"wig-5-5"}, "unknown"),
])
def test_native_lane_comparison(cli, mid, catalog, status):
    row, = live.lane_report([{"id": "a", "launch": f"{cli} --model {mid}"}], {cli: catalog})
    assert row["status"] == status
    if status == "unknown":
        assert row["reason"] == "ambiguous_version"


@pytest.mark.parametrize("updates", [
    {"state": []}, {"state": "current", "version": None}, {"state": "unknown", "reason": []},
])
def test_malformed_lane_state_is_unread_not_fresh_or_exception(tmp_path, updates):
    path = tmp_path / "s.json"
    lanes = live.lane_report([{"id": "a", "launch": "codex -m wig-6"}], {"codex": {"wig-6"}})
    data = write_state(path, [], lanes=lanes)
    data["lanes"][0].update(updates)
    path.write_text(json.dumps(data))
    assert live.block_lines(path) == [BAD_STATE]


@pytest.mark.parametrize("updates", [
    {"families": [{"family": "wig", "status": "fresh"}]},
    {"checked_at": "yesterday"}, {"error": {}}, {"error": False},
])
def test_invalid_state_defaults_never_claim_fresh(tmp_path, updates):
    path = tmp_path / "s.json"
    lanes = live.lane_report([{"id": "a", "launch": "codex -m wig-6"}], {"codex": {"wig-6"}})
    data = write_state(path, [], lanes=lanes)
    path.write_text(json.dumps({**data, **updates}))
    assert live.block_lines(path) == [BAD_STATE]


@pytest.mark.parametrize("field", ["reason", "newer"])
def test_limits_rejects_missing_comparison_fields(tmp_path, field):
    path = tmp_path / "state.json"
    lanes = live.lane_report([{"id": "a", "launch": "codex -m wig-6"}], {"codex": {"wig-6"}})
    data = write_state(path, [], lanes=lanes)
    del data["lanes"][0][field]
    path.write_text(json.dumps(data))
    assert live.block_lines(path) == [BAD_STATE]


def test_multiline_label_cannot_add_an_undated_line(tmp_path):
    path = tmp_path / "state.json"
    lanes = live.lane_report([{"id": "a\nundated", "launch": "codex -m wig-6"}],
                             {"codex": {"wig-6", "wig-7"}})
    data = live.stale_state_payload([], lanes=lanes)
    path.write_text(json.dumps(data))
    assert live.block_lines(path) == [BAD_STATE]


def test_lane_ignores_panel_proof():
    rows = live.lane_report([
        {"id": "a", "launch": "codex --model wig-6", "proof": "wig-6"},
        {"id": "b", "launch": "codex --model wig-6", "proof": "Wig 6"},
        {"id": "c", "launch": "codex --model wig-6"},
    ], {"codex": {"wig-6"}})
    assert all(row["status"] == "fresh" for row in rows)
    assert all(set(row) == set(rows[2]) for row in rows)


@pytest.mark.parametrize("launch,reason", [
    ("codex", "model_missing"), ("codex --model", "model_missing"),
    ("stranger --model wig-6", "program_unrecognized"),
    ("codex --model '", "launch_unparsed"), ("", "launch_unparsed"),
    (None, "launch_unparsed"), ("codex --model wig-6 -m wig-7", "launch_unparsed"),
    ("pi --model wig-6", "provider_missing"),
    ("codex --model wig-5-5", "ambiguous_version"),
    ("codex --model auto", "unversioned"),
])
def test_lane_unknown_never_claims_fresh(launch, reason):
    row, = live.lane_report([{"id": "a", "launch": launch}],
                           {"codex": {"wig-5-5", "auto"}, "pi": {"acme/wig-6"}})
    assert row["status"] == "unknown" and row["reason"] == reason


def test_lane_catalog_unread_and_id_missing():
    entry = {"id": "a", "launch": "codex --model wig-6"}
    assert live.lane_report([entry], {})[0]["reason"] == "catalog_unread"
    assert live.lane_report([entry], {"codex": {"wig-7"}})[0]["reason"] == "id_missing"


def test_limits_unreadable_state_is_explicit(tmp_path, monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError("unreadable state")
    monkeypatch.setattr(live.os, "open", denied)
    assert live.block_lines(tmp_path / "s.json") == [
        "модели: проверка устаревания не прочитана (ошибка чтения)"]


@pytest.mark.parametrize("default", ["", "            default_effort: medium\n"])
def test_family_cannot_fall_back_to_base_id_with_missing_effort(fake_registry, default):
    fake_registry.write_text(FAMILIES.replace("            default_effort: high\n  dup:", default + "  dup:"))
    with pytest.raises(ValueError, match="invalid default effort"):
        live.stale_report([agent("z1", "zap", "cursor-agent")], {"cursor-agent": {"zap-2.5"}})


def test_pi_family_without_provider_cannot_compare_another_id(fake_registry):
    with pytest.raises(ValueError, match="invalid provider"):
        live.stale_report([agent("w1", "wig", "pi")], {"pi": {"/wig-6"}})


def test_roster_entries_includes_launch_only(tmp_path, monkeypatch):
    (tmp_path / "roster.yaml").write_text('models:\n  - id: lane-a\n    launch: codex -m wig-6\n')
    monkeypatch.setattr(live, "ROOT", tmp_path)
    assert live.roster_entries() == [{"id": "lane-a", "launch": "codex -m wig-6"}]


def test_state_and_limits_include_lanes_metadata_and_compact_unknowns(tmp_path):
    entries = [{"id": "old", "launch": "codex --model wig-6"},
               {"id": "u1", "launch": "codex --model auto"},
               {"id": "u2", "launch": "stranger --model wig-6"},
               {"id": "u3", "launch": "pi --provider acme --model wig-6"},
               {"id": "u4", "launch": "codex --model absent-6"}]
    catalogs = {"codex": {"wig-6", "wig-6.1", "auto"}}
    lanes = live.lane_report(entries, catalogs)
    path = tmp_path / "state.json"
    meta = {"codex": {"fetched_at": cache_payload()["fetched_at"], "client_version": "1.2.3"}}
    write_state(path, [], lanes=lanes, catalog_metadata=meta)
    data = json.loads(path.read_text())
    assert data["lanes"] == [lane["comparison"] for lane in lanes] and data["catalog_metadata"] == meta
    assert all("status" not in row for row in data["lanes"])
    assert "roster" not in data
    lines = dated_lines(path)
    assert "устарело — полоса old (codex) 6 → 6.1" in lines
    assert any(line.startswith("не сравниваются: 2 записей (") for line in lines)
    assert any("каталоги не прочитаны: pi" in line for line in lines)
    assert any("статус не определён: полоса u4" in line for line in lines)
    assert len(lines) == 4


@pytest.mark.parametrize("client,installed,suffix", [
    ("1.2.3", "1.2.4", ": кэш 1.2.3, установлена 1.2.4"),
    ("1.2.3\nspoof", "1.2.4", ""), ("1.2.3", None, ""),
    ("v1.2.3", "1.2.4", ""), ("1.2.3", [1, 2, 4], ""),
])
def test_limits_catalog_mismatch_is_not_undetermined(tmp_path, client, installed, suffix):
    meta = {"codex": {"reason": "cache_client_mismatch", "client_version": client,
                      "installed_version": installed}}
    lanes = live.lane_report([{"id": "wig", "launch": "codex -m wig-6"}], {}, catalog_metadata=meta)
    path = tmp_path / "state.json"
    write_state(path, [], lanes=lanes, catalog_metadata=meta)
    lines = dated_lines(path)
    assert lines[0].startswith("сравнить нечего: не сравниваются 1 записей (")
    assert lines[1:] == [
        "каталоги не прочитаны: codex (список записан другой версией программы"
        + suffix + ") — устаревание не определено"]


@pytest.mark.parametrize("reason,text", [
    ("codex_version_unread", "версия программы не прочитана"),
    ("cache_date_expired", "список старше 3 суток"), ("new_reason", "new_reason"),
])
def test_limits_catalog_reason_words(tmp_path, reason, text):
    meta = {"codex": {"reason": reason}}
    lanes = live.lane_report([{"id": "a", "launch": "codex -m wig-6"}], {}, catalog_metadata=meta)
    path = tmp_path / "state.json"
    write_state(path, [], lanes=lanes, catalog_metadata=meta)
    lines = dated_lines(path)
    assert lines[0].startswith("сравнить нечего: не сравниваются 1 записей (")
    assert lines[1:] == [
        f"каталоги не прочитаны: codex ({text}) — устаревание не определено"]


def test_limits_permanent_reasons_count_records_once(tmp_path):
    entries = [{"id": f"p{i}", "launch": launch} for i, launch in enumerate([
        "codex", "pi -m wig-6", "codex -m '", "codex -m wig-5-5",
        "codex -m auto", "stranger -m wig-6"])]
    lanes = live.lane_report(entries, {})
    row = live._triple_row("pi", "", "wig-6", {})
    family = live._family_row("wig", [{**row, "reason": reason}
                                     for reason in ("ambiguous_version", "unversioned")])
    path = tmp_path / "state.json"
    write_state(path, [family], lanes=lanes)
    assert dated_lines(path) == [
        "сравнить нечего: не сравниваются 7 записей (нет номера версии, неоднозначная версия, "
        "строка запуска без модели, незнакомая программа или hw-run откажет в запуске; "
        "подробно: docs/HW_RUN_MODELS.md)"]


def test_limits_unknown_reasons_label_entities_and_never_drop_records(tmp_path):
    lanes = live.lane_report([{"id": "wig", "launch": "codex -m wig-6"}], {})
    lanes[0]["comparison"]["reason"] = "future_reason"
    row = live._triple_row("pi", "", "wig-6", {})
    families = [live._family_row(name, [{**row, "reason": reason} for reason in reasons])
                for name, reasons in [
                    ("wig", ["future_reason"]), ("empty", []),
                    ("mixed", ["catalog_unread", "future_reason", "unversioned"])]]
    path = tmp_path / "state.json"
    write_state(path, families, lanes=lanes)
    lines = dated_lines(path)
    assert lines[0].startswith("сравнить нечего: не сравниваются 4 записей (")
    assert lines[1:] == [
        "статус не определён: полоса wig, семейство empty, семейство mixed, семейство wig "
        "(подробно: docs/HW_RUN_MODELS.md)"]


def test_old_state_without_catalog_reason_is_valid(tmp_path):
    lanes = live.lane_report([{"id": "a", "launch": "codex -m wig-6"}], {})
    lanes[0].pop("catalog_reason", None)
    path = tmp_path / "state.json"
    write_state(path, [], lanes=lanes)
    assert live.read_state(path)["lanes"] == [lane["comparison"] for lane in lanes]
    lines = dated_lines(path)
    assert lines[0].startswith("сравнить нечего: не сравниваются 1 записей (")
    assert lines[1:] == [
        "каталоги не прочитаны: codex — устаревание не определено"]


@pytest.mark.parametrize("value", [None, 42, [], {}])
def test_catalog_reason_must_be_string_if_present(tmp_path, value):
    lanes = live.lane_report([{"id": "a", "launch": "codex -m wig-6"}], {})
    path = tmp_path / "state.json"
    data = live.stale_state_payload([], lanes=lanes, catalog_metadata={"codex": {"reason": value}})
    path.write_text(json.dumps(data))
    assert live.block_lines(path) == [BAD_STATE]


def test_stale_disjoint_versions_are_not_invented_as_common(fake_registry):
    entries = [agent("w1", "wig", "pi", "acme"), agent("w2", "wig", "opencode2", "acme")]
    catalogs = {"pi": {"acme/wig-6", "acme/wig-6.1"},
                "opencode2": {"acme/wig-6", "acme/wig-6.2"}}
    row = by_family(entries, catalogs)["wig"]
    assert row["status"] == "stale" and row["newer"] is None
    assert not row["unknown"]
    path = fake_registry.parent / "s.json"
    write_state(path, [row])
    assert "устарело — семейство wig 6 → opencode2: 6.2; pi: 6.1 (opencode2, pi); смена latest: docs/HW_RUN_MODELS.md" in dated_lines(path)


@pytest.mark.parametrize("families", [[], [{}], [{"family": "wig", "rows": [{"state": "typo"}]}]])
def test_limits_incomplete_report_never_claims_fresh(tmp_path, families):
    path = tmp_path / "s.json"
    data = write_state(path, [])
    path.write_text(json.dumps({**data, "families": families}))
    lines = live.block_lines(path)
    assert lines and "устаревших не найдено" not in "\n".join(lines)


@pytest.mark.parametrize("epoch", [float("nan"), float("inf"), time.time() + 86400])
def test_limits_invalid_check_time_never_claims_fresh(tmp_path, epoch):
    path = tmp_path / "s.json"
    data = write_state(path, [fresh_wig()])
    path.write_text(json.dumps({**data, "checked_at_epoch": epoch}))
    assert live.block_lines(path) == [BAD_STATE]


def test_atomic_write_keeps_preimage_when_replace_fails(tmp_path, monkeypatch):
    path = tmp_path / "s.json"
    path.write_text("preimage")
    def fail(source, target):
        assert Path(source).parent == path.parent
        assert stat.S_IMODE(Path(source).stat().st_mode) == 0o600
        raise OSError("replace failed")
    monkeypatch.setattr(live.os, "replace", fail)
    with pytest.raises(OSError):
        live.write_stale_json(path, [])
    assert path.read_text() == "preimage"
    assert list(tmp_path.iterdir()) == [path]


def test_version_key_compares_numerically():
    assert live.version_key("6") < live.version_key("6.1") < live.version_key("6.10")
    assert live.version_key("6") == live.version_key("6.0")
    assert live.version_key("6.2") < live.version_key("6.10")
    assert live.version_key("v6") == live.version_key("6")


def test_speed_and_effort_tails_do_not_change_line():
    base = live.parse_model_id("acme/wig-6")
    for tail in ("fast", "ultrafast", "flex", "low", "medium", "high", "xhigh", "max", "none"):
        parsed = live.parse_model_id("acme/wig-6-" + tail)
        assert parsed["line"] == base["line"] and parsed["version"] == base["version"], tail


def test_stale_when_newer_everywhere_names_largest_common(fake_registry):
    entries = [agent("w1", "wig", "pi", "acme"), agent("w2", "wig", "opencode2", "acme")]
    catalogs = {"pi": {"acme/wig-6", "acme/wig-6.1"}, "opencode2": {"acme/wig-6", "acme/wig-6.1", "acme/wig-6.10"}}
    row = by_family(entries, catalogs)["wig"]
    assert row["status"] == "stale"
    assert row["newer"] == "6.1"  # наибольшая ОБЩАЯ, не наибольшая вообще
    assert row["with_newer"] == ["opencode2", "pi"] and row["without_newer"] == []


def test_partial_when_newer_only_in_some_programs(fake_registry):
    entries = [agent("w1", "wig", "pi", "acme"), agent("w2", "wig", "opencode2", "acme")]
    catalogs = {"pi": {"acme/wig-6"}, "opencode2": {"acme/wig-6", "acme/wig-6.2"}}
    row = by_family(entries, catalogs)["wig"]
    assert row["status"] == "partial"
    assert row["with_newer"] == ["opencode2"] and row["without_newer"] == ["pi"]
    assert row["newer"] == "6.2"


def test_fresh_when_no_newer_anywhere_and_all_catalogs_read(fake_registry):
    entries = [agent("w1", "wig", "pi", "acme"), agent("w2", "wig", "opencode2", "acme")]
    catalogs = {"pi": {"acme/wig-6", "acme/wig-5.9"}, "opencode2": {"acme/wig-6", "acme/other-1"}}
    assert by_family(entries, catalogs)["wig"]["status"] == "fresh"


def test_pi_line_keeps_provider_prefix(fake_registry):
    # новее у ДРУГОГО провайдера pi — не новее этого семейства
    entries = [agent("w1", "wig", "pi", "acme")]
    catalogs = {"pi": {"acme/wig-6", "rival/wig-9"}}
    assert by_family(entries, catalogs)["wig"]["status"] == "fresh"


def test_opencode2_line_keeps_provider_prefix(fake_registry):
    entries = [agent("w2", "wig", "opencode2", "acme")]
    catalogs = {"opencode2": {"acme/wig-6", "openai/wig-9"}}
    assert by_family(entries, catalogs)["wig"]["status"] == "fresh"


def test_cursor_effort_id_compared_after_tail_strip(fake_registry):
    entries = [agent("z1", "zap", "cursor-agent")]
    catalogs = {"cursor-agent": {"zap-2.5-high", "zap-2.6-high", "zap-2.6-low"}}
    row = by_family(entries, catalogs)["zap"]
    assert row["status"] == "stale" and row["newer"] == "2.6"
    assert row["recorded"] == ["2.5"]


def test_unversioned_missing_from_catalog_is_unknown(fake_registry):
    entries = [agent("a1", "alias", "cursor-agent")]
    row = by_family(entries, {"cursor-agent": set()})["alias"]
    assert row["status"] == "unknown"
    assert row["unknown"][0]["reason"] == "id_missing"


def test_unknown_when_catalog_not_read(fake_registry):
    entries = [agent("w1", "wig", "pi", "acme")]
    row = by_family(entries, {})["wig"]
    assert row["status"] == "unknown"
    assert row["unknown"] == [{"cli": "pi", "reason": "catalog_unread"}]


def test_unknown_when_id_has_two_numeric_parts(fake_registry):
    entries = [agent("d1", "dup", "agy")]
    row = by_family(entries, {"agy": {"dup-5-5"}})["dup"]
    assert row["status"] == "unknown"
    assert row["unknown"] == [{"cli": "agy", "reason": "ambiguous_version"}]


def test_unknown_when_id_missing_from_catalog(fake_registry):
    entries = [agent("w1", "wig", "pi", "acme")]
    row = by_family(entries, {"pi": {"acme/other-1"}})["wig"]
    assert row["status"] == "unknown"
    assert row["unknown"] == [{"cli": "pi", "reason": "id_missing"}]


def test_empty_catalog_is_unknown_not_fresh(fake_registry):
    entries = [agent("w1", "wig", "pi", "acme")]
    assert by_family(entries, {"pi": set()})["wig"]["status"] == "unknown"


def test_unversioned_alias_cannot_be_stale(fake_registry):
    entries = [agent("a1", "alias", "cursor-agent")]
    row = by_family(entries, {"cursor-agent": {"auto"}})["alias"]
    assert row["status"] == "unversioned" and row["newer"] is None


def test_speed_variant_of_same_triple_is_not_a_second_opinion(fake_registry):
    # У обеих записей один итог семейства, но сравниваются оба id.
    entries = [agent("w1", "wig", "opencode2", "acme"),
               {"id": "w1f", "hw_run": {"family": "wig", "cli": "opencode2", "provider": "acme", "speed": "fast"}}]
    catalogs = {"opencode2": {"acme/wig-6", "acme/wig-6-fast", "acme/wig-7-fast"}}
    rows = live.stale_report(entries, catalogs)
    assert len(rows) == 1 and rows[0]["status"] == "stale" and rows[0]["newer"] == "7"


# --- файл состояния -------------------------------------------------------------------------


def test_write_stale_json_is_private_and_atomic(tmp_path):
    target = tmp_path / "state" / "models_stale.json"
    metadata = {"agy": {"reason": "FileNotFoundError"}}
    payload = live.write_stale_json(target, [], catalog_metadata=metadata)
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["checked_at"].endswith("+00:00")
    assert data["checked_at_epoch"] == payload["checked_at_epoch"]
    assert data["catalog_metadata"] == metadata
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert not [p for p in target.parent.iterdir() if p.name != target.name]
    # перезапись поверх существующего файла — тоже атомарная, без мусора рядом
    live.write_stale_json(target, [])
    json.loads(target.read_text(encoding="utf-8"))
    assert not [p for p in target.parent.iterdir() if p.name != target.name]


# --- блок `hw-run limits` -------------------------------------------------------------------


def test_unknown_comparison_overrides_contradictory_summary(tmp_path):
    path = tmp_path / "s.json"
    row = live._triple_row("pi", "acme", "acme/wig-6", {})
    data = write_state(path, [{**fresh_wig(), "rows": [row]}])
    data["families"][0].update({key: value for key, value in fresh_wig().items() if key != "rows"})
    path.write_text(json.dumps(data))
    lines = live.block_lines(path)
    assert "каталоги не прочитаны: pi" in "\n".join(lines)
    assert "устаревших не найдено" not in "\n".join(lines)
    assert "новее нет" not in "\n".join(lines)


def test_limits_dates_report_after_models_yaml_changes(fake_registry):
    path = fake_registry.parent / "s.json"
    entries = [agent("w1", "wig", "pi", "acme")]
    catalogs = {"pi": {"acme/wig-6"}}
    data = write_state(path, [by_family(entries, catalogs)["wig"]])
    fake_registry.write_text(FAMILIES.replace("latest: wig-6", "latest: wig-5"))
    assert by_family(entries, catalogs)["wig"]["status"] == "unknown"
    day = data["checked_at"][:10]
    assert live.block_lines(path)[0].startswith(
        f"модели (проверка {day}): устаревших не найдено среди 1 сравнённых")


def test_limits_block_says_unread_when_file_missing(tmp_path):
    assert live.block_lines(tmp_path / "none.json") == [
        "модели: проверка устаревания не прочитана (нет файла)"]


def test_limits_block_says_unread_when_file_is_garbage(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{ не json", encoding="utf-8")
    assert live.block_lines(path) == [BAD_STATE]
    path.write_text(json.dumps({"checked_at_epoch": "скоро", "families": "много"}), encoding="utf-8")
    assert live.block_lines(path) == [BAD_STATE]


def test_limits_block_says_stale_when_file_is_old(tmp_path):
    path = tmp_path / "s.json"
    checked = time.time() - 4 * 86400
    write_state(path, [fresh_wig()], now=checked)
    day = datetime.fromtimestamp(checked, timezone.utc).date().isoformat()
    assert live.block_lines(path) == [
        f"модели: проверка устаревания не прочитана (последний отчёт {day}, старше трёх суток)"]


def test_limits_block_lists_stale_and_partial_families(fake_registry, tmp_path):
    path = tmp_path / "s.json"
    entries = [agent("a", "wig", "pi", "acme"), agent("b", "wig", "opencode2", "acme"),
               agent("c", "zap", "cursor-agent")]
    catalogs = {"pi": {"acme/wig-6", "acme/wig-6.1"}, "opencode2": {"acme/wig-6", "acme/wig-6.1"},
                "cursor-agent": {"zap-2.5-high", "zap-2.6-high"}}
    rows = by_family(entries, catalogs)
    partial_rows = [*rows["zap"]["rows"], live._triple_row("agy", "", "zap-2.5", {"agy": {"zap-2.5"}})]
    write_state(path, [rows["wig"], live._family_row("zap", partial_rows)])
    assert dated_lines(path) == [
        "устарело — семейство wig 6 → 6.1 (opencode2, pi); смена latest: docs/HW_RUN_MODELS.md",
        "устарело — семейство zap 2.5 → 2.6 (есть: cursor-agent; нет: agy); смена latest: docs/HW_RUN_MODELS.md",
    ]


def test_limits_block_names_unread_catalogs_once(tmp_path):
    path = tmp_path / "s.json"
    missing = live._triple_row("agy", "", "wig-6", {})
    write_state(path, [live._family_row("other", [missing, missing]), fresh_wig()])
    summary, problem = dated_lines(path)
    assert summary == "сравнено: 1; не сравниваются: 1 (причины ниже)"
    assert problem == "каталоги не прочитаны: agy — устаревание не определено"


def test_limits_block_error_state_never_claims_fresh(tmp_path):
    path = tmp_path / "s.json"
    write_state(path, [fresh_wig()], error={"type": "OSError"})
    [line] = live.block_lines(path)
    assert line.startswith("модели (проверка 20") and line.endswith("): отчёт не составлен (OSError)")
    assert "устаревших не найдено" not in line


def alias_family():
    return live._family_row("alias", [live._triple_row("pi", "acme", "acme/auto", {"pi": {"acme/auto"}})])


def test_limits_block_all_fresh_is_one_short_line(tmp_path):
    path = tmp_path / "s.json"
    write_state(path, [fresh_wig(), alias_family()])
    lines = dated_lines(path)
    assert len(lines) == 1 and lines[0].startswith("устаревших не найдено среди 1 сравнённых")
    assert "; не сравниваются: 1 (" in lines[0]


def test_zero_comparisons_are_explicit(tmp_path):
    path = tmp_path / "s.json"
    write_state(path, [alias_family()])
    assert dated_lines(path)[0].startswith("сравнить нечего: не сравниваются 1 записей (")


def test_mixed_unversioned_family_is_not_fresh(fake_registry, tmp_path):
    fake_registry.write_text(FAMILIES.replace("default_model: 'acme/{latest}'", "default_model: acme/alias")
                             .replace("          'acme/{latest}':", "          acme/alias:"))
    entries = [agent("a", "wig", "pi", "acme"), agent("b", "wig", "opencode2", "acme")]
    row = by_family(entries, {"pi": {"acme/wig-6"}, "opencode2": {"acme/alias"}})["wig"]
    assert row["status"] == "unknown"
    path = tmp_path / "s.json"
    write_state(path, [row])
    assert dated_lines(path)[0].startswith("сравнить нечего: не сравниваются 1 записей (")


def test_missing_fast_default_is_unknown_regardless_of_roster_order(fake_registry):
    ordinary = agent("a", "wig", "opencode2", "acme")
    fast = agent("b", "wig", "opencode2", "acme")
    fast["hw_run"]["speed"] = "fast"
    catalogs = {"opencode2": {"acme/wig-6"}}
    row = by_family([ordinary, fast], catalogs)["wig"]
    assert row["status"] == "unknown"
    assert row == by_family([fast, ordinary], catalogs)["wig"]


def test_oversized_state_epoch_is_unread(tmp_path):
    path = tmp_path / "s.json"
    data = write_state(path, [fresh_wig()])
    path.write_text(json.dumps({**data, "checked_at_epoch": 10**400}))
    assert live.block_lines(path) == [BAD_STATE]


@pytest.mark.parametrize("version,newer", [("6", "6"), ("6.1", "6"), ("v6", "6.0")])
@pytest.mark.parametrize("kind", ["family", "lane"])
def test_state_rejects_newer_not_greater_than_version(tmp_path, version, newer, kind):
    path = tmp_path / "state.json"
    payload = write_state(path, [])
    row = {"cli": "codex", "provider": "", "id": "wig-6", "state": "newer",
           "reason": None, "version": version, "newer": newer,
           "newer_ids": [{"id": "wig-7", "version": "7"}]}
    if kind == "family":
        payload["families"] = [{"family": "wig", "rows": [row]}]
    else:
        payload["lanes"] = [{"lane": "a", **row}]
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        live.read_state(path)
    assert live.block_lines(path) == [BAD_STATE]


@pytest.mark.parametrize("stage", ["path", "read", "render"])
def test_block_contains_unexpected_errors(tmp_path, monkeypatch, stage):
    def fail(*args, **kwargs):
        raise RuntimeError("not shown")

    class BadPath:
        __fspath__ = fail

    path = tmp_path / "state.json"
    write_state(path, [fresh_wig()])
    if stage == "read":
        monkeypatch.setattr(live, "read_state", fail)
    if stage == "render":
        monkeypatch.setattr(live, "_render_stale_block", fail)
    if stage == "render":
        assert dated_lines(path) == ["отчёт не прочитан (сбой блока)"]
        return
    assert live.block_lines(BadPath() if stage == "path" else path) == [
        "модели: проверка устаревания не прочитана (сбой блока)"]


@pytest.mark.parametrize("kind", ["fifo", "large"])
def test_state_reader_rejects_nonregular_or_large_file(tmp_path, monkeypatch, kind):
    path = tmp_path / "state.json"
    if kind == "fifo":
        os.mkfifo(path)
    else:
        write_state(path, [fresh_wig()])
        monkeypatch.setattr(live, "STATE_MAX_BYTES", path.stat().st_size - 1)
    assert live.block_lines(path) == [BAD_STATE]


@pytest.mark.parametrize("now", [float("nan"), float("inf"), 0.0, 10**400])
def test_block_does_not_claim_fresh_with_invalid_clock(tmp_path, now):
    path = tmp_path / "state.json"
    write_state(path, [fresh_wig()])
    day = json.loads(path.read_text())["checked_at"][:10]
    assert live.block_lines(path, now) == [
        f"модели (проверка {day}): отчёт не прочитан (сбой блока)"]


def test_write_rejects_unreadable_payload_before_replacing_state(tmp_path):
    path = tmp_path / "state.json"
    write_state(path, [fresh_wig()])
    previous = path.read_bytes()
    lanes = live.lane_report([{"id": "a\nb", "launch": "codex"}], {})
    with pytest.raises(ValueError, match="lane_rows_invalid"):
        write_state(path, [], lanes=lanes)
    assert path.read_bytes() == previous


def test_cache_without_installed_version_is_unread(tmp_path):
    path = tmp_path / "cache.json"
    path.write_text(json.dumps(cache_payload()))
    ids, meta = live.read_codex_cache(path, None, now=NOW)
    assert ids is None and meta["reason"] == "codex_version_unread"
    assert meta["installed_version"] is None


@pytest.mark.parametrize("now", [float("nan"), float("inf"), float("-inf"), 10**400])
def test_invalid_clock_does_not_accept_cache(tmp_path, now):
    path = tmp_path / "cache.json"
    path.write_text(json.dumps(cache_payload()))
    ids, meta = live.read_codex_cache(path, "1.2.3", now=now)
    assert ids is None and meta["reason"]


@pytest.mark.parametrize("raw", [[], "broken", None])
def test_malformed_hw_run_block_is_not_silently_skipped(fake_registry, raw):
    entries = [agent("w1", "wig", "pi", "acme"), {"id": "w2", "hw_run": raw}]
    with pytest.raises(ValueError, match="invalid hw_run block"):
        live.stale_report(entries, {"pi": {"acme/wig-6"}})


@pytest.mark.parametrize("problem", ["missing_error", "duplicate_family", "duplicate_lane"])
def test_inconsistent_state_cannot_report_compared(tmp_path, problem):
    path = tmp_path / "state.json"
    lanes = live.lane_report([{"id": "a", "launch": "codex -m wig-6"}], {"codex": {"wig-6"}})
    data = write_state(path, [fresh_wig()], lanes=lanes)
    if problem == "missing_error":
        del data["error"]
    elif problem == "duplicate_family":
        data["families"] *= 2
    else:
        data["lanes"] *= 2
    path.write_text(json.dumps(data))
    assert live.block_lines(path) == [BAD_STATE]


@pytest.mark.parametrize("ids", [[], "wig-8", [{}], *(
    [{"id": f"wig-{v}", "version": v}] for v in ("5", "7", "9")
)])
def test_state_rejects_newer_ids_inconsistent_with_newer(tmp_path, ids):
    path = tmp_path / "state.json"
    row = live.lane_report([{"id": "a", "launch": "codex -m wig-6"}],
                           {"codex": {"wig-6", "wig-8"}})
    data = write_state(path, [], lanes=row)
    data["lanes"][0]["newer_ids"] = ids
    path.write_text(json.dumps(data))
    assert live.block_lines(path) == [BAD_STATE]


def test_cache_requires_object_root(tmp_path):
    path = tmp_path / "cache.json"
    path.write_text("[]")
    ids, meta = live.read_codex_cache(path, "1.2.3", now=NOW)
    assert ids is None and meta["reason"] == "ValueError"


def test_write_rejects_oversized_state_before_replacing_it(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    write_state(path, [fresh_wig()])
    previous = path.read_bytes()
    monkeypatch.setattr(live, "STATE_MAX_BYTES", len(previous) // 2)  # длина времени в файле плавает на байт-два
    with pytest.raises(ValueError, match="state_too_large"):
        write_state(path, [fresh_wig()])
    assert path.read_bytes() == previous


def test_duplicate_json_key_cannot_hide_error_or_missing_catalog(tmp_path):
    state = tmp_path / "state.json"
    data = write_state(state, [fresh_wig()])
    state.write_text('{"error": {"type": "failed"},' + json.dumps(data)[1:])
    assert live.block_lines(state) == [BAD_STATE]

    cache = tmp_path / "cache.json"
    cache.write_text('{"models": [],' + json.dumps(cache_payload())[1:])
    ids, meta = live.read_codex_cache(cache, "1.2.3", now=NOW)
    assert ids is None and meta["reason"] == "ValueError"


def test_state_file_is_private_under_hostile_umask(tmp_path):
    old = os.umask(0o777)
    try:
        live._write_private_json(tmp_path / "state.json", b"{}")
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "state.json").stat().st_mode) == 0o600


def test_fchmod_failure_closes_descriptor(tmp_path, monkeypatch):
    def fail(fd, mode):
        raise PermissionError("denied")
    monkeypatch.setattr(live.os, "fchmod", fail)
    before = len(os.listdir("/proc/self/fd"))
    with pytest.raises(PermissionError):
        live._write_private_json(tmp_path / "state.json", b"{}")
    assert len(os.listdir("/proc/self/fd")) == before
    assert list(tmp_path.iterdir()) == []


def _os_launcher(name: str) -> bool:
    return name in {"system", "popen", "posix_spawn", "posix_spawnp"} or name.startswith(("exec", "spawn"))


def _is_main_guard(test: ast.expr) -> bool:
    for comparison in ast.walk(test):
        if not isinstance(comparison, ast.Compare):
            continue
        operands = [comparison.left, *comparison.comparators]
        for left, op, right in zip(operands, comparison.ops, operands[1:]):
            if isinstance(right, ast.Name):
                left, right = right, left
            if (isinstance(op, ast.Eq) and isinstance(left, ast.Name) and left.id == "__name__"
                    and isinstance(right, ast.Constant) and right.value == "__main__"):
                return True
    return False


def test_library_has_no_program_launch_or_entry_point():
    tree = ast.parse(Path(live.__file__).read_text(encoding="utf-8"))
    nodes = list(ast.walk(tree))
    os_names = {"os"} | {alias.asname for node in nodes if isinstance(node, ast.Import)
                         for alias in node.names if alias.name == "os" and alias.asname}
    forbidden = {"subprocess", "signal"}
    for node in nodes:
        if isinstance(node, ast.Import):
            assert forbidden.isdisjoint(alias.name.split(".")[0] for alias in node.names), ast.unparse(node)
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden, ast.unparse(node)
            if node.module == "os":
                assert not any(_os_launcher(alias.name) for alias in node.names), ast.unparse(node)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in os_names:
            assert not _os_launcher(node.attr), ast.unparse(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.name != "main", node.name
        elif isinstance(node, ast.If):
            assert not _is_main_guard(node.test), ast.unparse(node.test)


@pytest.mark.parametrize("cli", ["pi", "opencode2", "agy", "cursor-agent"])
def test_default_effort_outside_efforts_is_not_compared(cli):
    block = {"cli": cli, "provider": "acme", "default_model": "wig",
             "models": {"wig": {"id": "wig-6", "default_effort": "medium",
                                "efforts": {"low": "wig-6-low", "high": "wig-6-high"}}}}
    with pytest.raises(ValueError, match="invalid default effort"):
        live._default_catalog_id(block)


def test_fdopen_failure_closes_descriptor(tmp_path, monkeypatch):
    opened = []
    real_mkstemp = live.tempfile.mkstemp

    def mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        opened.append(fd)
        return fd, name

    def fail(fd, mode):
        raise OSError("fdopen failed")

    monkeypatch.setattr(live.tempfile, "mkstemp", mkstemp)
    monkeypatch.setattr(live.os, "fdopen", fail)
    with pytest.raises(OSError, match="fdopen failed"):
        live._write_private_json(tmp_path / "state.json", b"{}")
    with pytest.raises(OSError):
        os.fstat(opened[0])
    assert list(tmp_path.iterdir()) == []


def test_refused_agent_is_not_compared(fake_registry):
    entries = [agent("a", "wig", "pi", "acme"), agent("b", "wig", "opencode2", "acme")]
    catalogs = {"pi": {"acme/wig-6"}, "opencode2": {"acme/wig-6"}}

    def admit(entry, block):
        return None if entry["id"] == "a" else recipe_admission(entry, block)

    [family] = live.stale_report(entries, catalogs, admitted_id=admit)
    reasons = {(row["cli"], row["state"], row["reason"]) for row in family["rows"]}
    assert ("pi", "unknown", "launch_refused") in reasons
    assert ("opencode2", "current", None) in reasons


def test_report_of_only_refused_agents_compares_nothing(fake_registry, tmp_path):
    path = tmp_path / "s.json"
    rows = live.stale_report([agent("a", "wig", "pi", "acme")], {"pi": {"acme/wig-6"}},
                             admitted_id=lambda entry, block: None)
    live.write_stale_json(path, rows, lanes=[])
    [line] = live.block_lines(path)
    assert "устаревших не найдено" not in line and "сравнить нечего" in line


def test_resolution_differing_from_recipe_fails_report(fake_registry):
    with pytest.raises(ValueError, match="differs from hw-run"):
        live.stale_report([agent("a", "wig", "pi", "acme")], {"pi": {"acme/wig-6"}},
                          admitted_id=lambda entry, block: {"cli": "pi", "provider": "acme", "id": "acme/other-6"})


def test_resolution_switching_program_fails_report(fake_registry):
    # другой roster у hw_run переводит агента на другую программу с тем же id
    with pytest.raises(ValueError, match="differs from hw-run"):
        live.stale_report([agent("a", "wig", "opencode2", "acme")], {"opencode2": {"acme/wig-6"}},
                          admitted_id=lambda entry, block: {"cli": "pi", "provider": "acme", "id": "acme/wig-6"})


def test_refused_pi_without_provider_still_writes(fake_registry, tmp_path):
    entry = agent("a", "wig", "pi")
    rows = live.stale_report([entry], {"pi": set()}, admitted_id=lambda entry, block: None)
    live.write_stale_json(tmp_path / "s.json", rows, lanes=[])
    assert "сравнить нечего" in live.block_lines(tmp_path / "s.json")[0]


def test_nested_metadata_keys_must_be_strings(tmp_path):
    with pytest.raises(ValueError):
        live.write_stale_json(tmp_path / "s.json", [], lanes=[], catalog_metadata={"pi": {"1": "a", 1: "b"}})
    assert not (tmp_path / "s.json").exists()


def test_real_roster_admission_matches_hw_run(monkeypatch):
    # настоящий roster и models.yaml: id допущенных агентов совпадают с разрешением hw_run
    monkeypatch.undo()
    import hw_run
    entries = [e for e in live.roster_entries() if isinstance(e.get("hw_run"), dict) and "family" in e["hw_run"]]
    assert entries
    for entry in entries:
        got = live.hw_run_catalog_id(entry, {})
        try:
            plan = hw_run._resolve_plan(entry["id"], fast_ok=True)
        except hw_run.HwRunError:
            assert got is None
            continue
        rid = plan["resolved_model_id"]
        assert got == {"cli": plan["cli"], "provider": plan["provider"],
                       "id": f"{plan['provider']}/{rid}" if plan["cli"] == "pi" else rid}


def test_metadata_with_non_string_keys_is_refused(tmp_path):
    with pytest.raises(ValueError):
        live.write_stale_json(tmp_path / "s.json", [], lanes=[], catalog_metadata={"1": {}, 1: {}})
    assert not (tmp_path / "s.json").exists()


def test_error_rejects_nested_non_string_keys(tmp_path):
    path = tmp_path / "s.json"
    with pytest.raises(ValueError, match="state_error_invalid"):
        live.write_stale_json(path, [], error={"type": "failed", "details": [{"1": "a", 1: "b"}]})
    assert not path.exists()


def test_partial_family_names_both_pi_providers(fake_registry, tmp_path):
    entries = [agent("a", "wig", "pi", "acme"), agent("b", "wig", "pi", "other")]
    report = live.stale_report(entries, {"pi": {"acme/wig-6", "acme/wig-7", "other/wig-6"}})
    path = tmp_path / "s.json"
    live.write_stale_json(path, report)
    assert "есть: pi/acme; нет: pi/other" in live.block_lines(path)[0]


def test_pi_provider_split_differently_fails_report(fake_registry):
    fake_registry.write_text(FAMILIES.replace("latest: wig-6", "latest: sub/wig-6"), encoding="utf-8")
    entry = agent("a", "wig", "pi", "acme")
    key = "acme/sub" + "/" + "wig-6"
    catalogs = {"pi": {key}}
    [family] = live.stale_report([entry], catalogs)
    assert family["rows"][0]["id"] == key
    with pytest.raises(ValueError, match="differs from hw-run"):
        live.stale_report([entry], catalogs,
                          admitted_id=lambda entry, block: {"cli": "pi", "provider": "acme/sub", "id": key})


def test_unexpandable_recipe_refused_by_hw_run_is_a_row(fake_registry, monkeypatch):
    def broken(raw, registry):
        raise live.model_registry.RegistryError("speed not supported")
    monkeypatch.setattr(live.model_registry, "family_block", broken)
    [family] = live.stale_report([agent("a", "wig", "pi", "acme")], {"pi": set()},
                                 admitted_id=lambda entry, block: None)
    assert [(row["cli"], row["reason"]) for row in family["rows"]] == [("pi", "launch_refused")]


def test_unexpandable_recipe_admitted_by_hw_run_fails_report(fake_registry, monkeypatch):
    def broken(raw, registry):
        raise live.model_registry.RegistryError("broken")
    monkeypatch.setattr(live.model_registry, "family_block", broken)
    with pytest.raises(ValueError, match="differs from hw-run"):
        live.stale_report([agent("a", "wig", "pi", "acme")], {"pi": set()},
                          admitted_id=lambda entry, block: {"cli": "pi", "provider": "acme", "id": "acme/wig-6"})


def test_deep_metadata_keys_must_be_strings(tmp_path):
    with pytest.raises(ValueError):
        live.write_stale_json(tmp_path / "s.json", [], lanes=[],
                              catalog_metadata={"pi": {"extra": {"1": "a", 1: "b"}}})
    assert not (tmp_path / "s.json").exists()
