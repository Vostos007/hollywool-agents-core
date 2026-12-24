"""Обзор моделей: версия семейства по программе (orchestration/model_registry.py).

Каталоги программ и пробы — синтетические, во временном файле обзора
(HW_RUN_MODELS_DISCOVERED). Программы не запускаются, сеть не нужна. Имена
семейств и id синтетические, как в test_model_registry.py."""

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))
import model_registry as mr  # noqa: E402

REGISTRY = """\
models:
  wig-6:
    runtimes: [pi]
  acme/wig-6:
    runtimes: [opencode2]
  test-paid-y-6:
    runtimes: [pi]
    cost: paid
families:
  wig:
    latest: wig-6
    recipes:
      opencode2:
        default_model: 'acme/{latest}'
        models:
          'acme/{latest}':
            efforts: {low: low, high: high}
            default_effort: high
      pi:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: low, high: high}
            default_effort: high
  paidy:
    latest: test-paid-y-6
    recipes:
      pi:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: low}
            default_effort: low
  paidz:
    latest: probe-paid-z-6
    paid_runtimes: [pi]
    recipes:
      pi:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: low}
            default_effort: low
  tails:
    latest: probe-argon-4
    recipes:
      agy:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts:
              low: '{latest}-low'
              medium: '{latest}-medium'
              high: '{latest}-high'
            default_effort: high
  flat:
    latest: probe-flat-x
    recipes:
      cursor-agent:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {}
  speed:
    latest: probe-sol-6
    speeds: [fast]
    recipes:
      opencode2:
        default_model: 'acme/{latest}'
        models:
          'acme/{latest}':
            efforts: {low: low}
            default_effort: low
"""

DAY = 86400
OC = {"family": "wig", "cli": "opencode2"}
PI = {"family": "wig", "cli": "pi", "provider": "prov"}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    path = tmp_path / "models.yaml"
    path.write_text(REGISTRY, encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    monkeypatch.setenv("HW_RUN_MODELS_DISCOVERED", str(tmp_path / "review" / "models_discovered.json"))
    mr.reset_discovered()
    return path


def review(catalogs, probes=(), *, age_s=0.0, catalog_age_s=None):
    """Файл обзора: catalogs {программа: [id]}, probes [(программа, id, статус[, причина, возраст_с])].
    age_s — возраст всего обзора; catalog_age_s {программа: возраст каталога} — «последний удачный»
    каталог программы, которую при последнем обзоре прочитать не удалось."""
    now = time.time() - age_s
    path = Path(mr.discovered_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    runtimes = {}
    for cli, ids in catalogs.items():
        at = now if catalog_age_s is None or cli not in catalog_age_s else time.time() - catalog_age_s[cli]
        error = None if catalog_age_s is None or cli not in catalog_age_s else "timeout"
        runtimes[cli] = {"ids": sorted(ids), "checked_at": _iso(at), "checked_at_epoch": at,
                         "error": error, "added": []}
    probe_rows = {}
    for cli, mid, status, *rest in probes:
        reason = rest[0] if rest else None
        age = rest[1] if len(rest) > 1 else 0.0
        at = time.time() - age
        probe_rows.setdefault(cli, {})[mid] = {"status": status, "at": _iso(at), "at_epoch": at,
                                                "reason": reason}
    payload = {"version": mr.DISCOVERED_VERSION, "checked_at": _iso(now), "checked_at_epoch": now,
               "previous_checked_at": None, "runtimes": runtimes, "probes": probe_rows}
    path.write_text(json.dumps(payload), encoding="utf-8")
    mr.reset_discovered()
    return path


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def block(**raw):
    return mr.family_block(raw)


def test_newer_version_is_taken_per_program_after_a_successful_probe(registry):
    review({"opencode2": ["acme/wig-6", "acme/wig-7"], "pi": ["prov/wig-6"]},
           [("opencode2", "acme/wig-7", "ok")])
    promotion_file([precord(mr.PROMOTE, "acme/wig-7")])  # запись есть — версия поднимается
    oc = block(**OC)
    assert oc["default_model"] == "acme/wig-7"
    assert oc["discovered"]["version"] == "7" and oc["discovered"]["from"] == "acme/wig-6"
    assert oc["models"]["acme/wig-7"] == {"efforts": {"low": "low", "high": "high"}, "default_effort": "high"}
    assert "acme/wig-6" in oc["models"]  # прежняя модель остаётся явно выбираемой
    pi = block(**PI)
    assert pi["default_model"] == "wig-6" and "discovered" not in pi  # в pi новой версии нет


def test_pi_takes_the_new_version_only_from_its_own_provider(registry):
    review({"pi": ["prov/wig-6", "other/wig-7"]}, [("pi", "other/wig-7", "ok")])
    assert block(**PI)["default_model"] == "wig-6"
    review({"pi": ["prov/wig-6", "prov/wig-7"]}, [("pi", "prov/wig-7", "ok")])
    promotion_file([precord(mr.PROMOTE, "wig-7", frm="wig-6", runtime="pi", provider="prov")])
    pi = block(**PI)
    assert pi["default_model"] == "wig-7" and pi["provider"] == "prov"


def test_without_probe_or_without_catalog_the_registry_recipe_stands(registry):
    review({"opencode2": ["acme/wig-6", "acme/wig-7"]})
    assert block(**OC)["default_model"] == "acme/wig-6"  # найдено, но не пробовано
    review({"opencode2": ["acme/wig-6", "acme/wig-7"]}, [("opencode2", "acme/wig-7", "failed", "model")])
    assert block(**OC)["default_model"] == "acme/wig-6"  # проба не удалась
    review({"pi": ["prov/wig-6"]}, [("opencode2", "acme/wig-7", "ok")])
    assert block(**OC)["default_model"] == "acme/wig-6"  # каталог программы не прочитан


def test_paid_family_or_paid_program_is_never_lifted(registry):
    review({"pi": ["prov/test-paid-y-6", "prov/test-paid-y-7", "prov/probe-paid-z-6", "prov/probe-paid-z-7"]},
           [("pi", "prov/test-paid-y-7", "ok"), ("pi", "prov/probe-paid-z-7", "ok")])
    assert block(family="paidy", cli="pi", provider="prov")["default_model"] == "test-paid-y-6"
    assert block(family="paidz", cli="pi", provider="prov")["default_model"] == "probe-paid-z-6"
    state, _ = mr.discovered()
    assert mr.pending_probes({"family": "paidy", "cli": "pi", "provider": "prov"}, state) == []
    assert mr.pending_probes({"family": "paidz", "cli": "pi", "provider": "prov"}, state) == []


def test_unknown_suffix_and_other_provider_are_not_the_same_model(registry):
    review({"opencode2": ["acme/wig-6", "acme/wig-7-highspeed", "openrouter/wig-7", "acme/wig-7-fast"]},
           [("opencode2", "acme/wig-7-highspeed", "ok"), ("opencode2", "openrouter/wig-7", "ok"),
            ("opencode2", "acme/wig-7-fast", "ok")])
    oc = block(**OC)
    assert oc["default_model"] == "acme/wig-6" and "discovered" not in oc
    state, _ = mr.discovered()
    assert mr.pending_probes(OC, state) == []


def test_newest_probed_version_wins_and_a_failed_one_is_skipped(registry):
    review({"opencode2": ["acme/wig-6", "acme/wig-7", "acme/wig-8", "acme/wig-9"]},
           [("opencode2", "acme/wig-9", "failed", "rate_limited"), ("opencode2", "acme/wig-8", "ok"),
            ("opencode2", "acme/wig-7", "ok")])
    promotion_file([precord(mr.PROMOTE, "acme/wig-8"), precord(mr.PROMOTE, "acme/wig-7")])
    assert block(**OC)["default_model"] == "acme/wig-8"


def test_recipe_pinned_below_latest_waits_for_the_latest(registry, tmp_path, monkeypatch):
    data = yaml.safe_load(REGISTRY)
    data["families"]["wig"]["latest"] = "wig-7"
    data["families"]["wig"]["recipes"]["pi"]["default_model"] = "wig-6"
    data["families"]["wig"]["recipes"]["pi"]["models"] = {"wig-6": {"efforts": {"high": "high"}, "default_effort": "high"}}
    path = tmp_path / "pinned.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    review({"pi": ["prov/wig-6", "prov/wig-6.5"]}, [("pi", "prov/wig-6.5", "ok")])
    assert block(**PI)["default_model"] == "wig-6"  # ниже latest семейства — не берётся
    review({"pi": ["prov/wig-6", "prov/wig-6.5", "prov/wig-7"]}, [("pi", "prov/wig-7", "ok")])
    promotion_file([precord(mr.PROMOTE, "wig-7", frm="wig-6", runtime="pi", provider="prov")])
    assert block(**PI)["default_model"] == "wig-7"


def test_missing_stale_or_invalid_review_means_models_yaml_only(registry):
    state, note = mr.discovered()
    assert state is None and "нет" in note
    assert block(**OC)["default_model"] == "acme/wig-6"
    path = review({"opencode2": ["acme/wig-6", "acme/wig-7"]}, [("opencode2", "acme/wig-7", "ok")], age_s=8 * DAY)
    state, note = mr.discovered()
    assert state is None and "7 суток" in note
    assert block(**OC)["default_model"] == "acme/wig-6"
    for broken in ('{"version": 1, "runtimes": []}', '{"version": 2}', 'not json',
                   json.dumps({"version": 1, "checked_at": _iso(time.time()), "checked_at_epoch": time.time(),
                               "previous_checked_at": None, "probes": {},
                               "runtimes": {"opencode2": {"ids": ["bad id;rm -rf"], "checked_at": _iso(time.time()),
                                                          "checked_at_epoch": time.time(), "error": None, "added": []}}})):
        path.write_text(broken, encoding="utf-8")
        mr.reset_discovered()
        state, note = mr.discovered()
        assert state is None and "формат" in note
        assert block(**OC)["default_model"] == "acme/wig-6"


def test_one_stale_program_catalog_does_not_cancel_the_others(registry):
    review({"opencode2": ["acme/wig-6", "acme/wig-7"], "pi": ["prov/wig-6", "prov/wig-7"]},
           [("opencode2", "acme/wig-7", "ok"), ("pi", "prov/wig-7", "ok")], catalog_age_s={"pi": 8 * DAY})
    promotion_file([precord(mr.PROMOTE, "acme/wig-7")])
    assert block(**OC)["default_model"] == "acme/wig-7"
    assert block(**PI)["default_model"] == "wig-6"
    state, _ = mr.discovered()
    assert state.catalog("opencode2") == frozenset({"acme/wig-6", "acme/wig-7"})
    assert state.catalog("pi") is None and state.catalog("agy") is None


def test_registry_check_knows_the_lifted_ids_for_their_program(registry):
    review({"opencode2": ["acme/wig-6", "acme/wig-7"]}, [("opencode2", "acme/wig-7", "ok")])
    mr.check("acme/wig-7", "opencode2")
    assert mr.find("acme/wig-7") == {"runtimes": ["opencode2"]}
    assert mr.status("acme/wig-7") == ("enabled", None) and mr.auto_pick("acme/wig-7")
    with pytest.raises(mr.ModelRefused) as refused:
        mr.check("acme/wig-7", "pi")
    assert refused.value.kind == "runtime"
    assert mr.find("acme/wig-8") is None  # не пробованная версия реестру неизвестна


def test_explicit_registry_record_of_the_new_version_wins(registry, tmp_path, monkeypatch):
    data = yaml.safe_load(REGISTRY)
    data["models"]["acme/wig-7"] = {"runtimes": ["opencode2"], "status": "disabled", "disabled_reason": "выключена в тесте"}
    path = tmp_path / "explicit.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    review({"opencode2": ["acme/wig-6", "acme/wig-7"]}, [("opencode2", "acme/wig-7", "ok")])
    assert block(**OC)["default_model"] == "acme/wig-6"  # явная запись сильнее обзора


def test_disabled_or_explicit_only_base_model_keeps_the_family_on_models_yaml(registry, tmp_path, monkeypatch):
    data = yaml.safe_load(REGISTRY)
    data["models"]["acme/wig-6"] = {"runtimes": ["opencode2"], "auto_pick": False}
    path = tmp_path / "base.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    review({"opencode2": ["acme/wig-6", "acme/wig-7"]}, [("opencode2", "acme/wig-7", "ok")])
    assert block(**OC)["default_model"] == "acme/wig-6"


def test_speed_variants_and_unversioned_families_are_not_lifted(registry):
    review({"opencode2": ["acme/probe-sol-6", "acme/probe-sol-7", "acme/probe-sol-7-fast"],
            "cursor-agent": ["probe-flat-x", "probe-flat-y"]},
           [("opencode2", "acme/probe-sol-7", "ok"), ("opencode2", "acme/probe-sol-7-fast", "ok"),
            ("cursor-agent", "probe-flat-y", "ok")])
    promotion_file([precord(mr.PROMOTE, "acme/probe-sol-7", frm="acme/probe-sol-6", family="speed")])
    assert block(family="speed", cli="opencode2")["default_model"] == "acme/probe-sol-7"
    assert block(family="speed", cli="opencode2", speed="fast")["default_model"] == "acme/probe-sol-6-fast"
    assert block(family="flat", cli="cursor-agent")["default_model"] == "probe-flat-x"
    state, _ = mr.discovered()
    assert mr.pending_probes({"family": "flat", "cli": "cursor-agent"}, state) == []


def test_effort_variants_follow_the_version_and_drop_missing_levels(registry):
    ids = ["probe-argon-4-low", "probe-argon-4-medium", "probe-argon-4-high",
           "probe-argon-5-low", "probe-argon-5-high"]
    review({"agy": ids}, [("agy", "probe-argon-5-high", "ok")])
    promotion_file([precord(mr.PROMOTE, "probe-argon-5", frm="probe-argon-4",
                            family="tails", runtime="agy")])
    agy = block(family="tails", cli="agy")
    assert agy["default_model"] == "probe-argon-5"
    # high — со своей пробой; low без пробы остаётся models.yaml (v4)
    assert agy["models"]["probe-argon-5"]["efforts"]["high"] == "probe-argon-5-high"
    assert agy["models"]["probe-argon-5"]["efforts"]["low"] == "probe-argon-4-low"
    assert agy["models"]["probe-argon-5"]["default_effort"] == "high"
    state, _ = mr.discovered()
    assert [item["id"] for item in mr.pending_probes({"family": "tails", "cli": "agy"}, state)] == [
        "probe-argon-5-low"]


def test_alias_after_filter_is_rechecked_by_adoptable(registry, tmp_path, monkeypatch):
    """Фильтр после алиаса: явный id чужого провайдера не попадает в очередь (Codex P1 #1)."""
    data = yaml.safe_load(REGISTRY)
    data["families"]["wig"]["recipes"]["opencode2"]["models"]["acme/wig-7"] = {
        "id": "other/alien-99", "efforts": {"low": "low", "high": "high"}, "default_effort": "high"}
    path = tmp_path / "alias.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    review({"opencode2": ["acme/wig-6", "acme/wig-7", "other/alien-99"]})
    state, _ = mr.discovered()
    assert [item["id"] for item in mr.pending_probes(OC, state)] == []
    assert block(**OC)["default_model"] == "acme/wig-6"


def test_paid_base_blocks_effort_id_in_probe_queue(registry, tmp_path, monkeypatch):
    """cost: paid у базового id — очередь не берёт id уровня (Codex P1 #2)."""
    data = yaml.safe_load(REGISTRY)
    data["models"]["probe-argon-5"] = {"runtimes": ["agy"], "cost": "paid"}
    data["models"]["probe-argon-5-high"] = {"runtimes": ["agy"]}
    path = tmp_path / "paid-base.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    review({"agy": ["probe-argon-4-low", "probe-argon-4-medium", "probe-argon-4-high",
                    "probe-argon-5-low", "probe-argon-5-high"]})
    state, _ = mr.discovered()
    assert "probe-argon-5-high" not in [item["id"] for item in
                                        mr.pending_probes({"family": "tails", "cli": "agy"}, state)]
    assert block(family="tails", cli="agy")["default_model"] == "probe-argon-4"


def test_unprobed_effort_stays_on_models_yaml(registry):
    """Успех пробы high не делает low discovered (Codex P1 #3)."""
    ids = ["probe-argon-4-low", "probe-argon-4-medium", "probe-argon-4-high",
           "probe-argon-5-low", "probe-argon-5-high"]
    review({"agy": ids}, [("agy", "probe-argon-5-high", "ok")])
    promotion_file([precord(mr.PROMOTE, "probe-argon-5", frm="probe-argon-4",
                            family="tails", runtime="agy")])
    agy = block(family="tails", cli="agy")
    assert agy["models"]["probe-argon-5"]["efforts"]["high"] == "probe-argon-5-high"
    assert agy["models"]["probe-argon-5"]["efforts"]["low"] == "probe-argon-4-low"


def test_level_missing_from_the_new_catalog_falls_back_to_models_yaml(registry):
    """У новой версии в каталоге только high: low и medium не пропадают из карты (запрос уровня
    не отказывает из-за обзора), а запускают прежний id из models.yaml (Codex, круг 4)."""
    ids = ["probe-argon-4-low", "probe-argon-4-medium", "probe-argon-4-high", "probe-argon-5-high"]
    review({"agy": ids}, [("agy", "probe-argon-5-high", "ok")])
    promotion_file([precord(mr.PROMOTE, "probe-argon-5", frm="probe-argon-4",
                            family="tails", runtime="agy")])
    agy = block(family="tails", cli="agy")
    assert agy["default_model"] == "probe-argon-5"
    assert agy["models"]["probe-argon-5"]["efforts"] == {
        "low": "probe-argon-4-low", "medium": "probe-argon-4-medium", "high": "probe-argon-5-high"}
    assert agy["models"]["probe-argon-5"]["default_effort"] == "high"
    assert agy["discovered"]["levels"] == {"high": "probe-argon-5-high"}  # только со своей пробой


def test_level_added_by_an_explicit_new_version_entry_is_never_taken_unprobed(registry, tmp_path, monkeypatch):
    """Явная запись новой версии в рецепте добавляет max: без каталога и пробы этот id не выбирается
    ни как discovered, ни как откат (в models.yaml такого уровня нет) — уровня просто нет."""
    data = yaml.safe_load(REGISTRY)
    data["families"]["tails"]["recipes"]["agy"]["models"]["probe-argon-5"] = {
        "efforts": {"low": "probe-argon-5-low", "high": "probe-argon-5-high", "max": "probe-argon-5-max"},
        "default_effort": "high"}
    path = tmp_path / "explicit-version.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    old = ["probe-argon-4-low", "probe-argon-4-medium", "probe-argon-4-high"]
    # max есть в каталоге, но не пробован; low не пробован
    review({"agy": old + ["probe-argon-5-low", "probe-argon-5-high", "probe-argon-5-max"]},
           [("agy", "probe-argon-5-high", "ok")])
    promotion_file([precord(mr.PROMOTE, "probe-argon-5", frm="probe-argon-4",
                            family="tails", runtime="agy")])
    agy = block(family="tails", cli="agy")
    assert agy["default_model"] == "probe-argon-5"
    assert agy["models"]["probe-argon-5"]["efforts"] == {
        "low": "probe-argon-4-low", "medium": "probe-argon-4-medium", "high": "probe-argon-5-high"}
    assert agy["discovered"]["levels"] == {"high": "probe-argon-5-high"}
    state, _ = mr.discovered()
    assert sorted(item["id"] for item in mr.pending_probes({"family": "tails", "cli": "agy"}, state)) == [
        "probe-argon-5-low", "probe-argon-5-max"]  # уровни ждут своей пробы
    # тот же рецепт, max в каталоге нет — id всё равно не выбирается
    review({"agy": old + ["probe-argon-5-low", "probe-argon-5-high"]}, [("agy", "probe-argon-5-high", "ok")])
    agy = block(family="tails", cli="agy")
    assert "probe-argon-5-max" not in agy["models"]["probe-argon-5"]["efforts"].values()
    # со своей успешной пробой и каталогом уровень подхватывается
    review({"agy": old + ["probe-argon-5-low", "probe-argon-5-high", "probe-argon-5-max"]},
           [("agy", "probe-argon-5-high", "ok"), ("agy", "probe-argon-5-max", "ok")])
    agy = block(family="tails", cli="agy")
    assert agy["models"]["probe-argon-5"]["efforts"]["max"] == "probe-argon-5-max"
    assert agy["discovered"]["levels"] == {"high": "probe-argon-5-high", "max": "probe-argon-5-max"}
    # модель ушла из каталога, а ok пробы остался: id без каталога не выбирается
    review({"agy": old[:1] + old[2:] + ["probe-argon-5-high"]},
           [("agy", "probe-argon-5-high", "ok"), ("agy", "probe-argon-5-max", "ok")])
    agy = block(family="tails", cli="agy")
    assert agy["models"]["probe-argon-5"]["efforts"] == {
        "low": "probe-argon-4-low", "medium": "probe-argon-4-medium", "high": "probe-argon-5-high"}


def test_unprobed_level_is_adopted_only_with_its_own_successful_probe(registry):
    """Успех пробы одного id уровня не открывает соседний: medium без своей пробы остаётся на
    models.yaml, даже когда его id есть в каталоге; discovered — ровно пробованные id."""
    ids = ["probe-argon-4-low", "probe-argon-4-medium", "probe-argon-4-high",
           "probe-argon-5-low", "probe-argon-5-medium", "probe-argon-5-high"]
    review({"agy": ids}, [("agy", "probe-argon-5-high", "ok"), ("agy", "probe-argon-5-low", "ok")])
    promotion_file([precord(mr.PROMOTE, "probe-argon-5", frm="probe-argon-4",
                            family="tails", runtime="agy")])
    agy = block(family="tails", cli="agy")
    assert agy["models"]["probe-argon-5"]["efforts"] == {
        "low": "probe-argon-5-low", "medium": "probe-argon-4-medium", "high": "probe-argon-5-high"}
    assert agy["discovered"]["levels"] == {"low": "probe-argon-5-low", "high": "probe-argon-5-high"}
    assert mr.default_catalog_id(agy) == "probe-argon-5-high"


def test_unconnected_marks_all_confined_clis_awaiting_and_unlisted_manual(registry):
    """Все 6 CLIs из CONFINED_PROBE_RUNTIMES ждут автоматической read-only пробы (awaiting_probe),
    тогда как прочие программы вне списка (custom-cli) помечаются manual_probe; TOOLLESS_RUNTIMES
    остаётся ('pi',). probe_plan у codex/claude сохраняет базовый id модели."""
    ids = ["probe-argon-4-low", "probe-argon-4-medium", "probe-argon-4-high",
           "probe-argon-5-low", "probe-argon-5-high"]
    review({"agy": ids, "pi": ["prov/wig-6", "prov/wig-7"]})
    state, _ = mr.discovered()
    rows = {(row["runtime"], row["id"]): row for row in mr.unconnected(state, used={"pi": ["prov/wig-6"]})}
    assert rows[("agy", "probe-argon-5-high")]["why"] == "awaiting_probe"
    assert rows[("agy", "probe-argon-5-low")]["why"] == "awaiting_probe"
    assert rows[("agy", "probe-argon-5-high")]["family"] == "tails"
    assert rows[("pi", "prov/wig-7")]["why"] == "awaiting_probe"
    # пробованная — с теми же причинами, что и раньше: неудача видна, соседний уровень ждёт пробы
    review({"agy": ids}, [("agy", "probe-argon-5-high", "failed", "model")])
    state, _ = mr.discovered()
    rows = {(row["runtime"], row["id"]): row for row in mr.unconnected(state)}
    assert rows[("agy", "probe-argon-5-high")]["why"] == "probe_failed"
    assert rows[("agy", "probe-argon-5-low")]["why"] == "awaiting_probe"
    assert mr.TOOLLESS_RUNTIMES == ("pi",)
    assert set(mr.CONFINED_PROBE_RUNTIMES) == {"pi", "agy", "codex", "claude", "cursor-agent", "opencode2"}
    codex_plan = mr.probe_plan({"cli": "codex", "default_model": "gpt-6.3-sol",
                                "models": {"gpt-6.3-sol": {"efforts": {"low": "low", "high": "high"},
                                                           "default_effort": "high"}}})
    assert (codex_plan["resolved_model_id"], codex_plan["native_effort_token"]) == ("gpt-6.3-sol", "high")


def test_pending_probes_are_newest_first_up_to_the_first_success(registry):
    review({"opencode2": ["acme/wig-6", "acme/wig-7", "acme/wig-8", "acme/wig-9"]},
           [("opencode2", "acme/wig-9", "failed", "model")])
    state, _ = mr.discovered()
    pending = mr.pending_probes(OC, state)
    assert [item["id"] for item in pending] == ["acme/wig-8", "acme/wig-7"]  # 9 пробована меньше суток назад
    assert mr.probe_plan(pending[0]["block"]) == {
        "cli": "opencode2", "provider": None, "model_key": "acme/wig-8", "resolved_model_id": "acme/wig-8",
        "requested_effort": "high", "native_effort_token": "high", "efforts": {"low": "low", "high": "high"}}
    review({"opencode2": ["acme/wig-6", "acme/wig-7", "acme/wig-8", "acme/wig-9"]},
           [("opencode2", "acme/wig-9", "failed", "model", DAY + 60)])
    state, _ = mr.discovered()
    assert [item["id"] for item in mr.pending_probes(OC, state)] == ["acme/wig-9", "acme/wig-8", "acme/wig-7"]
    review({"opencode2": ["acme/wig-6", "acme/wig-7", "acme/wig-8", "acme/wig-9"]},
           [("opencode2", "acme/wig-8", "ok")])
    state, _ = mr.discovered()
    assert [item["id"] for item in mr.pending_probes(OC, state)] == ["acme/wig-9"]  # 7 ниже успешной 8
    review({"opencode2": ["acme/wig-6", "acme/wig-7", "acme/wig-8", "acme/wig-9"]},
           [("opencode2", "acme/wig-9", "ok")])
    state, _ = mr.discovered()
    assert mr.pending_probes(OC, state) == []  # самая новая пробована — пробовать нечего
    assert mr.pending_probes(PI, state) == []  # в pi новой версии нет


def test_pi_probe_names_the_provider_qualified_id(registry):
    review({"pi": ["prov/wig-6", "prov/wig-7"]})
    state, _ = mr.discovered()
    [pending] = mr.pending_probes(PI, state)
    assert pending["id"] == "prov/wig-7"
    assert mr.probe_plan(pending["block"]) == {
        "cli": "pi", "provider": "prov", "model_key": "wig-7", "resolved_model_id": "wig-7",
        "requested_effort": "high", "native_effort_token": "high", "efforts": {"low": "low", "high": "high"}}


def test_first_run_without_a_record_rides_the_recipe_until_it_appears(registry):
    """Возврат ревью 4, круг 2, находка 1 (блокирующая), инвариант 1 «запись раньше
    состояния»: обзор v2 с двумя успешными пробами и пустым журналом (обновление с
    базового коммита) — первый обычный запуск планирует рецепт, а не v2: ни в каком
    случае поднятая версия не планируется без записи. Запись появилась (обслуживание
    журнала: refresh/проба/ночная проверка) — версия поднимается."""
    review({"opencode2": ["acme/wig-6", "acme/wig-7"], "pi": ["prov/wig-6", "prov/wig-7"]},
           [("opencode2", "acme/wig-7", "ok"), ("pi", "prov/wig-7", "ok")])
    assert block(**OC)["default_model"] == "acme/wig-6"  # журнал пуст: умолчание — рецепт
    assert block(**PI)["default_model"] == "wig-6"
    promotion_file([precord(mr.PROMOTE, "acme/wig-7"),
                    precord(mr.PROMOTE, "wig-7", frm="wig-6", runtime="pi", provider="prov")])
    assert block(**OC)["default_model"] == "acme/wig-7"  # запись есть — версия поднята
    assert block(**PI)["default_model"] == "wig-7"


def test_the_lift_skips_a_newer_version_without_a_record(registry):
    """Инвариант 1, путь выбора не обойти: умолчанием становится первая ЗАПИСАННАЯ версия —
    новейшая с пробой, но без записи, пропускается, а не поднимается."""
    review({"opencode2": ["acme/wig-6", "acme/wig-7", "acme/wig-8"]},
           [("opencode2", "acme/wig-7", "ok"), ("opencode2", "acme/wig-8", "ok")])
    promotion_file([precord(mr.PROMOTE, "acme/wig-7")])
    assert block(**OC)["default_model"] == "acme/wig-7"  # 8 без записи пропущена
    promotion_file([precord(mr.PROMOTE, "acme/wig-8", frm="acme/wig-7")])
    assert block(**OC)["default_model"] == "acme/wig-8"


def test_expand_roster_follows_the_lift(registry):
    review({"opencode2": ["acme/wig-6", "acme/wig-7"]}, [("opencode2", "acme/wig-7", "ok")])
    promotion_file([precord(mr.PROMOTE, "acme/wig-7")])
    roster = {"models": [{"id": "worker", "hw_run": {"cli": "opencode2", "family": "wig"}}]}
    expanded = mr.expand_roster(roster)["models"][0]["hw_run"]
    assert expanded["default_model"] == "acme/wig-7" and expanded["discovered"]["version"] == "7"


def test_review_file_is_read_only_through_a_plain_file(registry):
    path = review({"opencode2": ["acme/wig-6", "acme/wig-7"]}, [("opencode2", "acme/wig-7", "ok")])
    link = path.with_name("link.json")
    link.symlink_to(path)
    assert mr.read_discovered(link) is None  # симлинк не читается
    assert mr.read_discovered(path) is not None
    assert mr.discovered_path() == path


def test_snapshot_keeps_one_reading_of_every_file(registry):
    """Все ответы внутри блока — по одному чтению реестра, обзора и журнала."""
    path = review({"opencode2": ["acme/wig-6", "acme/wig-7"]}, [("opencode2", "acme/wig-7", "ok")])
    promotion_file([precord(mr.PROMOTE, "acme/wig-7")])
    block = {"family": "wig", "cli": "opencode2"}

    def answers():
        return mr._load(), mr._read_data(), mr.family_block(dict(block)), mr.discovered(), mr.promotions_view(), mr.read_promotions()
    before = answers()
    with mr.snapshot():
        assert answers() == before
        registry.write_text("models: {}\nfamilies: {}\n", encoding="utf-8")
        path.unlink()
        mr.promotions_path().unlink()
        assert answers() == before
    assert mr._load() == {} and mr.discovered()[0] is None and mr.promotions_view() == {}


def test_rejected_review_is_read_once(registry, monkeypatch):
    """Причина отказа — про тот же файл, что не прошёл проверку, а не про прочитанный следом."""
    path = review({"opencode2": ["acme/wig-6"]})
    path.write_text("{}", encoding="utf-8")
    reads, real = [], mr._read_json

    def read(*args):
        reads.append(1)
        value = real(*args)
        path.write_text('{"version": 1}', encoding="utf-8")
        return value
    monkeypatch.setattr(mr, "_read_json", read)
    with mr.snapshot():
        assert mr.discovered() == mr.discovered() == (None, "неверный формат") and len(reads) == 1


def test_discovered_path_env_then_state_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HW_RUN_MODELS_DISCOVERED", str(tmp_path / "x.json"))
    assert mr.discovered_path() == tmp_path / "x.json"
    monkeypatch.delenv("HW_RUN_MODELS_DISCOVERED")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert mr.discovered_path() == tmp_path / "state" / "hw-run" / "models_discovered.json"


def test_money_refusal_candidates_are_not_queued_or_lifted(registry, tmp_path, monkeypatch):
    """Три вида отказа денег: cost paid, paid_runtimes записи, openrouter — не в очередь проб и не в выбор."""
    data = yaml.safe_load(REGISTRY)
    data["models"]["acme/wig-7"] = {"runtimes": ["opencode2"], "cost": "paid"}
    data["models"]["acme/wig-8"] = {"runtimes": ["opencode2"], "paid_runtimes": ["opencode2"]}
    data["models"]["openrouter/wig-9"] = {"runtimes": ["opencode2"]}
    path = tmp_path / "money.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    review({"opencode2": ["acme/wig-6", "acme/wig-7", "acme/wig-8", "openrouter/wig-9", "acme/wig-10"]},
           [("opencode2", "acme/wig-7", "ok"), ("opencode2", "acme/wig-8", "ok"),
            ("opencode2", "openrouter/wig-9", "ok"), ("opencode2", "acme/wig-10", "ok")])
    promotion_file([precord(mr.PROMOTE, "acme/wig-10")])
    assert block(**OC)["default_model"] == "acme/wig-10"  # платным/чужим openrouter не подхватываем
    state, _ = mr.discovered()
    assert [item["id"] for item in mr.pending_probes(OC, state)] == []  # успех 10 — ниже нечего
    # без успешной 10: платная 7/8 и openrouter 9 не попадают в очередь
    review({"opencode2": ["acme/wig-6", "acme/wig-7", "acme/wig-8", "openrouter/wig-9"]})
    state, _ = mr.discovered()
    assert mr.pending_probes(OC, state) == []
    assert block(**OC)["default_model"] == "acme/wig-6"


def test_alien_provider_and_family_alias_is_not_adopted(registry):
    """Кандидат с другим префиксом провайдера и другим шаблоном семейства не выбирается."""
    review({"opencode2": ["acme/wig-6", "other/alien-99"]},
           [("opencode2", "other/alien-99", "ok")])
    assert block(**OC)["default_model"] == "acme/wig-6"
    state, _ = mr.discovered()
    assert mr.pending_probes(OC, state) == []
    base = mr.parse_model_id("acme/wig-6")
    assert not mr.can_adopt("other/alien-99", cli="opencode2", block=mr._recipe(OC, mr._read_data()),
                            family="wig", data=mr._read_data(), base=base)


def test_failed_probe_survives_catalog_disappearance_and_return(registry):
    """История проб по (runtime, id) переживает исчезновение модели; повтор не раньше суток."""
    path = review({"opencode2": ["acme/wig-6", "acme/wig-7"]},
                  [("opencode2", "acme/wig-7", "failed", "model")])
    previous = mr.read_discovered(path, max_age_s=None)
    # модель исчезла из каталога
    gone = mr.build_review(previous, {"opencode2": {"acme/wig-6"}}, {}, now=time.time())
    assert "acme/wig-7" in gone["probes"]["opencode2"]
    # вернулась через 2 с — проба младше суток, в очередь не ставится
    returned = mr.validate_review(mr.build_review(
        mr.validate_review(gone), {"opencode2": {"acme/wig-6", "acme/wig-7"}}, {}, now=time.time() + 2))
    assert returned.probe("opencode2", "acme/wig-7")["status"] == "failed"
    assert mr.pending_probes(OC, returned, now=time.time() + 2) == []
    # спустя сутки — можно снова
    assert [item["id"] for item in mr.pending_probes(OC, returned, now=time.time() + DAY + 3)] == ["acme/wig-7"]


# --- записи подъёмов версий (PR-4) -----------------------------------------------------------------


def promotion_file(rows):
    """Файл записей подъёмов рядом с обзором; строка — одна запись."""
    path = mr.promotions_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    mr.reset_discovered()
    return path


def precord(kind, to, frm="acme/wig-6", *, family="wig", runtime="opencode2",
            provider=None, reason=None, ts=None):
    """Запись подъёма с валидной формой (время — сейчас, если не задано)."""
    return {"ts": time.time() if ts is None else ts, "kind": kind, "family": family,
            "runtime": runtime, "provider": provider, "from": frm, "to": to,
            "reason": reason, "task_type": None}


def test_promotions_file_lives_next_to_the_overview_and_bad_lines_are_skipped(registry):
    assert mr.promotions_path() == Path(mr.discovered_path()).with_name("promotions.jsonl")
    path = promotion_file([
        precord(mr.PROMOTE, "acme/wig-7"),
        {"kind": "unknown", "ts": 1, "family": "wig", "runtime": "opencode2", "provider": None,
         "from": "acme/wig-6", "to": "acme/wig-8", "reason": None, "task_type": None},
        precord(mr.PROMOTE, "acme/wig-8", ts="soon"),  # не число
        precord(mr.DEMOTE, "acme/wig-8", reason="score_code_0.30_vs_0.90"),
        precord(mr.CONFIRM, "acme/wig-7", reason="не годится: пробел и не-ASCII"),
    ])
    rows = mr.read_promotions(path)
    assert [row["kind"] for row in rows] == [mr.PROMOTE, mr.DEMOTE]
    # последняя запись про версию побеждает: 7 — подтверждена, 8 — откачена
    view = mr.promotions_view(path)
    key = ("wig", "opencode2", None)
    assert set(view) == {key}
    assert mr.promotion_status(view[key]["acme/wig-7"]) == "pending"
    assert mr.promotion_status(view[key]["acme/wig-8"]) == "demoted"
    assert mr.promotion_status(view[key].get("acme/wig-9")) is None  # записи нет


def test_reader_keeps_the_oldest_demote_under_the_size_cap(registry):
    """Возврат ревью 3, заметка 2: лимит числа записей — у свёртки, не у читателя. 201
    валидная запись общим размером меньше лимита байт не теряет самую старую (единственный
    demote версии с успешной пробой в каталоге): иначе откат молча исчезает и версия
    снова становится кандидатом на подъём."""
    review({"opencode2": ["acme/wig-6", "acme/wig-7"]}, [("opencode2", "acme/wig-7", "ok")])
    rows = [precord(mr.DEMOTE, "acme/wig-7", reason="score_code_0.30_vs_0.90")]
    rows += [precord(mr.PROMOTE, f"acme/wig-8-{n:03d}", reason="probe_ok") for n in range(200)]
    path = promotion_file(rows)
    assert path.stat().st_size < mr.PROMOTIONS_MAX_BYTES  # лимит байт не достигнут
    assert mr.promotions_broken(path) is False
    assert len(mr.read_promotions(path)) == 201  # ни одной записи читатель не отбросил
    view = mr.promotions_view(path)
    assert mr.promotion_status(view[("wig", "opencode2", None)]["acme/wig-7"]) == "demoted"
    # откат действует: умолчание — models.yaml, а не снятая версия
    assert block(**OC)["default_model"] == "acme/wig-6"


def test_demoted_version_is_not_lifted_until_cleared_or_newer(registry):
    review({"opencode2": ["acme/wig-6", "acme/wig-7", "acme/wig-8"]},
           [("opencode2", "acme/wig-7", "ok"), ("opencode2", "acme/wig-8", "ok")])
    promotion_file([precord(mr.PROMOTE, "acme/wig-7"), precord(mr.PROMOTE, "acme/wig-8"),
                    precord(mr.DEMOTE, "acme/wig-8", reason="score_code_0.30_vs_0.90")])
    # откаченная 8 не поднимается: идёт более старая записанная прошедшая пробу 7
    assert block(**OC)["default_model"] == "acme/wig-7"
    # слово владельца (--clear-demote) возвращает версию
    promotion_file([precord(mr.PROMOTE, "acme/wig-7"), precord(mr.PROMOTE, "acme/wig-8"),
                    precord(mr.DEMOTE, "acme/wig-8", reason="score_code_0.30_vs_0.90"),
                    precord(mr.CLEAR, "acme/wig-8", reason="owner_cleared")])
    assert block(**OC)["default_model"] == "acme/wig-8"


def test_confirmed_review_never_takes_a_lifted_version(registry):
    """Рискованное ревью (confirmed_only, PR-4a): никакая поднятая версия не запускается —
    умолчание models.yaml всегда: без записей, ждущая проверки, подтверждённая и
    возвращённая владельцем (допуск подтверждённых подъёмов — следующий PR). Обычный
    запуск версию поднимает как раньше."""
    review({"opencode2": ["acme/wig-6", "acme/wig-7", "acme/wig-8"]},
           [("opencode2", "acme/wig-7", "ok"), ("opencode2", "acme/wig-8", "ok")])
    # записей нет вовсе: подъёма нет ни у обычного запуска, ни у рискованного ревью —
    # без записи версия не поднимается (инвариант 1: запись раньше состояния)
    assert block(**OC)["default_model"] == "acme/wig-6"
    assert mr.family_block(dict(OC), confirmed_only=True)["default_model"] == "acme/wig-6"
    # 8 ждёт проверки, 7 подтверждена: обычный запуск — 8, рискованное ревью — рецепт
    promotion_file([precord(mr.CONFIRM, "acme/wig-7", reason="score_ok_code"),
                    precord(mr.PROMOTE, "acme/wig-8", frm="acme/wig-7")])
    assert block(**OC)["default_model"] == "acme/wig-8"
    assert mr.family_block(dict(OC), confirmed_only=True)["default_model"] == "acme/wig-6"
    # 8 возвращена владельцем: рискованное ревью всё равно на рецепте
    promotion_file([precord(mr.CONFIRM, "acme/wig-7", reason="score_ok_code"),
                    precord(mr.PROMOTE, "acme/wig-8", frm="acme/wig-7"),
                    precord(mr.CLEAR, "acme/wig-8", frm="acme/wig-7", reason="owner_cleared")])
    assert mr.family_block(dict(OC), confirmed_only=True)["default_model"] == "acme/wig-6"


def test_truncated_journal_fails_closed_and_is_reported(registry):
    """Возврат ревью 2, находка 3: частично дописанная последняя строка журнала (обрезка
    записи demote) — журнал нечитаем: снятая версия не поднимается снова (fail closed),
    promotions_broken видит брак, view журналу не верит."""
    review({"opencode2": ["acme/wig-6", "acme/wig-8"]}, [("opencode2", "acme/wig-8", "ok")])
    promotion_file([precord(mr.PROMOTE, "acme/wig-8"),
                    precord(mr.DEMOTE, "acme/wig-8", reason="score_code_0.30_vs_0.90")])
    assert block(**OC)["default_model"] == "acme/wig-6"  # откат действует — умолчание yaml
    path = mr.promotions_path()
    path.write_bytes(path.read_bytes()[:-5])  # запись demote дописана не вся
    mr.reset_discovered()
    assert block(**OC)["default_model"] == "acme/wig-6"  # fail closed: снятая не вернулась
    assert mr.promotions_broken() is True
    assert mr.promotions_view() == {}  # частичному журналу не верят


def test_unreadable_or_over_limit_journal_fails_closed(registry):
    """Возврат ревью 2: журнал больше рабочего лимита байт читателю не читается — подъём
    закрыт (fail closed), а не «откатов нет — поднимай что угодно» (тот же класс, что
    находка 3: потеря записей об откате)."""
    review({"opencode2": ["acme/wig-6", "acme/wig-8"]}, [("opencode2", "acme/wig-8", "ok")])
    promotion_file([precord(mr.PROMOTE, "acme/wig-8")])
    assert block(**OC)["default_model"] == "acme/wig-8"
    path = mr.promotions_path()
    fill = b"overflow\n" * (mr.PROMOTIONS_MAX_BYTES // 8 + 1)  # полные строки, но за лимитом
    path.write_bytes(path.read_bytes() + fill)
    mr.reset_discovered()
    assert block(**OC)["default_model"] == "acme/wig-6"  # fail closed: умолчание yaml
    assert mr.promotions_broken() is True


def test_old_v1_review_is_rejected_with_a_named_note(registry):
    """Обзор старого формата (v1): обзора нет, причина названа прямо — не безымянный
    «неверный формат»; после refresh файл переписывается в v2 (это тест инструментов)."""
    payload = {"version": 1, "checked_at": _iso(time.time()), "checked_at_epoch": time.time(),
               "runtimes": {}, "probes": {}}
    path = Path(mr.discovered_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    mr.reset_discovered()
    state, note = mr.discovered()
    assert state is None and note == "старый формат (v1)"
    path.write_text("{not json", encoding="utf-8")
    mr.reset_discovered()
    state, note = mr.discovered()
    assert state is None and note == "неверный формат"
