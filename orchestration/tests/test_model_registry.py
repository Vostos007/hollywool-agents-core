"""Канонический реестр моделей: models.yaml + orchestration/model_registry.py.

Имена моделей в тестах синтетические (probe-model-x, test-disabled-y); id из канона читаются
из models.yaml, а не пишутся строкой."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "orchestration"))
import model_registry as mr  # noqa: E402

CLI = REPO / "orchestration" / "model_registry.py"
SEED = """\
# комментарий шапки сохраняется
models:
  # про живую
  test-live-a:
    runtimes: [pi]
    status: enabled
  test-disabled-y:
    runtimes: [pi]
    status: disabled
    disabled_reason: "выключена в тесте"
    auto_pick: false
"""


@pytest.fixture
def reg(tmp_path, monkeypatch):
    path = tmp_path / "models.yaml"
    path.write_text(SEED, encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    return path


def cli(reg_path, *args):
    env = {**os.environ, "HW_MODEL_REGISTRY": str(reg_path)}
    return subprocess.run([sys.executable, str(CLI), *args], capture_output=True, text=True, env=env)


def test_registry_path_env_then_repo_default(monkeypatch, tmp_path):
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(tmp_path / "x.yaml"))
    assert mr.registry_path() == tmp_path / "x.yaml"
    monkeypatch.delenv("HW_MODEL_REGISTRY")
    assert mr.registry_path() == REPO / "models.yaml"


def test_find_status_runtimes(reg):
    assert mr.find("test-live-a")["runtimes"] == ["pi"]
    assert mr.status("test-live-a") == ("enabled", None)
    assert mr.status("test-disabled-y") == ("disabled", "выключена в тесте")
    assert mr.status("probe-model-x") == ("unknown", None)
    assert mr.runtimes("test-live-a") == ["pi"] and mr.runtimes("probe-model-x") == []


def test_snapshot_reads_the_registry_once_and_only_inside_the_block(reg, monkeypatch):
    parsed, real = [], mr._parse
    monkeypatch.setattr(mr, "_parse", lambda text: parsed.append(1) or real(text))
    name = next(iter(mr._load()))
    text, changed = reg.read_text(encoding="utf-8"), name + "-new"
    parsed.clear()
    with mr.snapshot():
        mr.find(name)["runtimes"].append("чужое")
        mr._load()[name]["runtimes"].append("чужое")
        mr._read_data().clear()
        reg.write_text(text.replace(name, changed), encoding="utf-8")
        assert "чужое" not in mr.runtimes(name) and mr.find(changed) is None and len(parsed) == 1
    assert mr.find(name) is None and mr.find(changed) and len(parsed) == 3


def test_snapshot_ends_with_an_error_and_does_not_keep_one(reg):
    text = reg.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError), mr.snapshot():
        reg.unlink()
        for broken in (None, "models: [\n"):
            if broken is not None:
                reg.write_text(broken, encoding="utf-8")
            with pytest.raises(mr.RegistryError):
                mr.find("test-live-a")
        reg.write_text(text, encoding="utf-8")
        assert mr.find("test-live-a")
        raise RuntimeError
    reg.unlink()
    with pytest.raises(mr.RegistryError):
        mr.find("test-live-a")


def test_snapshot_reads_the_registry_file_once_even_when_its_models_are_wrong(reg, monkeypatch):
    """Верный YAML с неверными моделями: данные и отказ — по одному чтению, обзор при этом не трогается."""
    text = reg.read_text(encoding="utf-8")
    reg.write_text("models: {a: 1}\n", encoding="utf-8")
    reads, real = [], type(reg).read_text
    monkeypatch.setattr(type(reg), "read_text", lambda self, *a, **k: reads.append(self) or real(self, *a, **k))
    monkeypatch.setattr(mr, "discovered", lambda *a: pytest.fail("исходным данным обзор не нужен"))
    with mr.snapshot():
        assert mr._read_data() == {"models": {"a": 1}} == mr._read_data()
        reg.write_text(text, encoding="utf-8")
        with pytest.raises(mr.RegistryError):
            mr.find("test-live-a")
        assert reads == [reg]


def test_snapshot_is_over_for_a_task_that_outlives_the_block(reg):
    import asyncio

    async def ask():
        return mr.find("test-live-a")

    async def main():
        with mr.snapshot():
            assert mr.find("test-live-a")
            task = asyncio.create_task(ask())
        reg.write_text("models: {}\n", encoding="utf-8")
        return await task
    assert asyncio.run(main()) is None


def test_unknown_model_is_refused_with_the_add_command(reg):
    with pytest.raises(mr.ModelRefused) as info:
        mr.check("probe-model-x", "pi")
    assert info.value.kind == "unknown"
    text = str(info.value)
    assert "неизвестная модель probe-model-x" in text and "не запускаю" in text
    assert f"python3 {CLI} --add probe-model-x --runtimes pi" in text


def test_disabled_model_is_refused_with_reason_and_enable_command(reg):
    with pytest.raises(mr.ModelRefused) as info:
        mr.check("test-disabled-y", "pi")
    assert info.value.kind == "disabled"
    assert "выключена в тесте" in str(info.value) and "--enable test-disabled-y" in str(info.value)


def test_undeclared_runtime_is_refused_and_a_declared_one_passes(reg):
    mr.check("test-live-a", "pi")
    mr.check("test-live-a")  # без runtime — только имя и статус
    with pytest.raises(mr.ModelRefused) as info:
        mr.check("test-live-a", "codex")
    assert info.value.kind == "runtime" and "не заявлена для codex" in str(info.value)
    assert "--add test-live-a --runtimes codex" in str(info.value)


def test_cli_add_new_then_check_ok(reg):
    assert cli(reg, "--check", "probe-model-x", "--runtime", "pi").returncode == 2
    done = cli(reg, "--add", "probe-model-x", "--runtimes", "pi,codex", "--min-version", "6", "--role", "r1")
    assert done.returncode == 0, done.stderr
    assert cli(reg, "--check", "probe-model-x", "--runtime", "codex").returncode == 0
    entry = yaml.safe_load(reg.read_text(encoding="utf-8"))["models"]["probe-model-x"]
    assert entry["runtimes"] == ["pi", "codex"] and entry["min_version"] == 6 and entry["roles"] == ["r1"]


def test_cli_add_on_existing_appends_runtime_without_duplicates(reg):
    assert cli(reg, "--add", "test-live-a", "--runtimes", "codex,pi").returncode == 0
    assert mr.runtimes("test-live-a") == ["pi", "codex"]


def test_cli_disable_needs_reason_and_enable_clears_it(reg):
    assert cli(reg, "--disable", "test-live-a").returncode == 2
    assert cli(reg, "--disable", "test-live-a", "--reason", "сломана").returncode == 0
    assert mr.status("test-live-a") == ("disabled", "сломана")
    assert cli(reg, "--check", "test-live-a").returncode == 2
    assert cli(reg, "--enable", "test-disabled-y").returncode == 0
    assert mr.status("test-disabled-y")[0] == "enabled"
    data = yaml.safe_load(reg.read_text(encoding="utf-8"))["models"]["test-disabled-y"]
    assert "disabled_reason" not in data


def test_cli_check_exit_codes_and_message(reg):
    bad = cli(reg, "--check", "probe-model-x")
    assert bad.returncode == 2 and "неизвестная модель probe-model-x" in bad.stdout + bad.stderr
    assert cli(reg, "--check", "test-live-a", "--runtime", "pi").returncode == 0


def test_cli_list_names_every_model(reg):
    out = cli(reg, "--list").stdout
    assert "test-live-a" in out and "test-disabled-y" in out


def test_writes_keep_comments_and_leave_no_temp_files(reg):
    cli(reg, "--add", "probe-model-x", "--runtimes", "pi")
    cli(reg, "--disable", "test-live-a", "--reason", "r")
    text = reg.read_text(encoding="utf-8")
    assert "# комментарий шапки сохраняется" in text and "# про живую" in text
    assert sorted(p.name for p in reg.parent.iterdir()) == [f".{reg.name}.lock", reg.name]


def test_unparsable_registry_is_not_overwritten(reg):
    reg.write_text("models: [not, a, map]\n", encoding="utf-8")
    before = reg.read_text(encoding="utf-8")
    assert cli(reg, "--add", "probe-model-x", "--runtimes", "pi").returncode == 2
    assert reg.read_text(encoding="utf-8") == before


def test_empty_models_block_is_a_valid_empty_registry_and_add_fills_it(tmp_path, monkeypatch):
    path = tmp_path / "models.yaml"
    path.write_text("models:\n", encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    assert mr.status("probe-model-x") == ("unknown", None)
    assert cli(path, "--add", "probe-model-x", "--runtimes", "pi").returncode == 0
    mr.check("probe-model-x", "pi")


def test_a_comment_inside_a_record_does_not_leave_the_old_status_behind(reg):
    reg.write_text(
        "models:\n  test-live-a:\n    runtimes: [pi]\n  # комментарий внутри записи\n"
        "    status: enabled\n  test-other-b:\n    runtimes: [pi]\n", encoding="utf-8")
    assert cli(reg, "--disable", "test-live-a", "--reason", "r").returncode == 0
    assert mr.status("test-live-a") == ("disabled", "r")
    assert mr.status("test-other-b")[0] == "enabled"
    assert "# комментарий внутри записи" in reg.read_text(encoding="utf-8")
    assert reg.read_text(encoding="utf-8").count("status:") == 1


def test_a_key_line_with_a_trailing_comment_is_found(reg):
    reg.write_text("models:\n  test-live-a:  # хвост\n    runtimes: [pi]\n", encoding="utf-8")
    assert cli(reg, "--add", "test-live-a", "--runtimes", "codex").returncode == 0
    assert mr.runtimes("test-live-a") == ["pi", "codex"]
    assert reg.read_text(encoding="utf-8").count("test-live-a:") == 1


def test_parallel_writers_lose_nothing(reg):
    env = {**os.environ, "HW_MODEL_REGISTRY": str(reg)}
    procs = [subprocess.Popen([sys.executable, str(CLI), "--add", f"probe-par-{i}", "--runtimes", "pi"],
                              env=env) for i in range(10)]
    procs.append(subprocess.Popen([sys.executable, str(CLI), "--disable", "test-live-a", "--reason", "r"],
                                  env=env))
    assert [p.wait() for p in procs] == [0] * 11
    models = yaml.safe_load(reg.read_text(encoding="utf-8"))["models"]
    assert all(f"probe-par-{i}" in models for i in range(10))
    assert models["test-live-a"]["status"] == "disabled"


@pytest.mark.parametrize("value", ["sk-SYNTHETIC-SECRET", "gh" + "p_SYNTHETICSYNTHETICSYNTHETIC1234",
                                   "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"])
def test_token_like_values_are_never_echoed(reg, value):
    with pytest.raises(mr.ModelRefused) as info:
        mr.check(value, "pi")
    assert value not in str(info.value) and value[:12] not in str(info.value)
    done = cli(reg, "--check", value)
    assert done.returncode == 2 and value[:12] not in done.stdout + done.stderr


def test_ordinary_ids_with_dots_and_slashes_are_still_shown(reg):
    with pytest.raises(mr.ModelRefused) as info:
        mr.check("vendor-plan/model-5.3-flash", "pi")
    assert "vendor-plan/model-5.3-flash" in str(info.value)


def test_openrouter_is_refused_for_money_even_when_registered(reg):
    cli(reg, "--add", "openrouter/probe-model-x", "--runtimes", "opencode2")
    with pytest.raises(mr.ModelRefused) as info:
        mr.check("openrouter/probe-model-x", "opencode2")
    assert info.value.kind == "paid"


def test_cost_paid_entry_is_refused_unless_explicitly_allowed(tmp_path, monkeypatch):
    path = tmp_path / "m.yaml"
    path.write_text("models:\n  probe-paid-z:\n    runtimes: [pi]\n    cost: paid\n", encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    with pytest.raises(mr.ModelRefused) as info:
        mr.check("probe-paid-z", "pi")
    assert info.value.kind == "paid" and "платн" in str(info.value)
    mr.check("probe-paid-z", "pi", allow_paid=True)


def test_generated_id_keeps_the_family_paid_guard_whichever_recipe_declares_it_first(tmp_path, monkeypatch):
    """id из latest семейства (не явная запись) хранит paid_runtimes семьи на каждом маршруте
    семьи, а не только на том рецепте, что объявил id первым: порядок ключей YAML (safe_dump
    с sort_keys) не должен снимать платный guard с маршрута."""
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump({
        "models": {},
        "families": {"wig": {"latest": "wig-9", "paid_runtimes": ["pi"], "recipes": {
            "pi": {"default_model": "{latest}", "models": {"{latest}": {"efforts": {"low": "low"}}}},
            "codex": {"default_model": "{latest}", "models": {"{latest}": {"efforts": {"low": "low"}}}},
        }}},
    }, sort_keys=True))  # codex оказывается раньше pi
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    assert mr.runtimes("wig-9") == ["codex", "pi"]
    assert mr.find("wig-9")["paid_runtimes"] == ["pi"]
    mr.check("wig-9", "codex")
    with pytest.raises(mr.ModelRefused) as info:
        mr.check("wig-9", "pi")
    assert info.value.kind == "paid"


# --- канон репозитория ---

def _canon():
    return yaml.safe_load((REPO / "models.yaml").read_text(encoding="utf-8"))["models"]


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-sonnet-5-5"])
def test_canon_claude_runtime_and_not_pi(model, monkeypatch):
    monkeypatch.delenv("HW_MODEL_REGISTRY", raising=False)
    mr.check(model, "claude")
    with pytest.raises(mr.ModelRefused) as info:
        mr.check(model, "pi")
    assert info.value.kind == "runtime"


def test_canon_is_valid_and_disabled_entries_carry_a_reason():
    models = _canon()
    assert models
    for mid, entry in models.items():
        assert entry.get("runtimes"), mid
        assert entry.get("status", "enabled") in ("enabled", "disabled"), mid
        if entry.get("status") == "disabled":
            assert entry.get("disabled_reason"), mid


@pytest.mark.parametrize(
    "pair",
    yaml.safe_load((REPO / "orchestration/tests/data/consumer_runtime_pairs.yaml").read_text(encoding="utf-8")),
)
def test_shopware_consumer_pair_passes_canon_check(pair, monkeypatch):
    monkeypatch.delenv("HW_MODEL_REGISTRY", raising=False)
    assert pair["expected"] in {"ok", "refused_paid"}
    if pair["expected"] == "refused_paid":
        with pytest.raises(mr.ModelRefused) as info:
            mr.check(pair["id"], pair["runtime"])
        assert info.value.kind == "paid"
        mr.check(pair["id"], pair["runtime"], allow_paid=True)
    else:
        mr.check(pair["id"], pair["runtime"])


def test_paid_runtime_is_fail_closed_when_runtime_unspecified(tmp_path, monkeypatch):
    path = tmp_path / "models.yaml"
    path.write_text("models:\n  probe-route:\n    runtimes: [pi, api]\n    paid_runtimes: [api]\n", encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    mr.check("probe-route", "pi")
    with pytest.raises(mr.ModelRefused) as info:
        mr.check("probe-route")
    assert info.value.kind == "paid"
    with pytest.raises(mr.ModelRefused) as info:
        mr.check("probe-route", "api")
    assert info.value.kind == "paid"
    mr.check("probe-route", "api", allow_paid=True)


@pytest.mark.parametrize("value", ["[pI]", "[api]", "pi", "[1]", "~"])
def test_route_only_runtimes_must_be_subset_of_runtimes(tmp_path, monkeypatch, value):
    """Заметка ревью: опечатка или не-список в route_only_runtimes — отказ реестра, а не тихо
    открытый маршрут."""
    path = tmp_path / "models.yaml"
    path.write_text(f"models:\n  probe-route:\n    runtimes: [pi, agy]\n    route_only_runtimes: {value}\n",
                    encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    with pytest.raises(mr.RegistryError, match="route_only_runtimes"):
        mr.check("probe-route", "agy")
    path.write_text("models:\n  probe-route:\n    runtimes: [pi, agy]\n    route_only_runtimes: [pi]\n",
                    encoding="utf-8")
    mr.check("probe-route", "agy")


def test_canon_has_no_openrouter_route():
    """Деньги: openrouter не зовём никогда (владелец 21.09) — канон таких маршрутов не держит."""
    for mid in _canon():
        assert "openrouter" not in mid.lower().split("/")[0], mid


def test_canon_terra_is_available_through_codex_and_pi_from_version_6():
    ids = [m for m, e in _canon().items() if "terra_worker" in (e.get("roles") or [])]
    assert len(ids) == 1
    entry = _canon()[ids[0]]
    assert {"codex", "pi"} <= set(entry["runtimes"]) and entry["min_version"] == 6
    mr.check(ids[0], "codex")
    mr.check(ids[0], "pi")


@pytest.mark.parametrize("mid", ["gpt-6.2-sol", "gpt-6.2-astra"])
def test_canon_62_runtimes(mid, monkeypatch):
    monkeypatch.delenv("HW_MODEL_REGISTRY", raising=False)
    for runtime in ("pi", "codex"):
        mr.check(mid, runtime)
    with pytest.raises(mr.ModelRefused) as info:
        mr.check(mid, "api", allow_paid=True)
    assert info.value.kind == "runtime"
    assert "не заявлена для api" in str(info.value)


def test_canon_kimi_is_disabled_and_never_auto_picked():
    ids = [m for m, e in _canon().items() if "kimi-code" in e["runtimes"]]
    assert len(ids) == 1
    entry = _canon()[ids[0]]
    assert entry["status"] == "disabled" and entry["auto_pick"] is False
    assert entry["disabled_reason"] == "модели сейчас нет"
    with pytest.raises(mr.ModelRefused) as info:
        mr.check(ids[0])
    assert info.value.kind == "disabled"


def test_canon_covers_every_final_effort_id_of_the_roster():
    roster = yaml.safe_load((REPO / "roster.yaml").read_text(encoding="utf-8"))["models"]
    canon = _canon()
    for entry in roster:
        block = entry.get("hw_run") or {}
        for key, spec in (block.get("models") or {}).items():
            for token in ((spec or {}).get("efforts") or {}).values():
                if block["cli"] in ("agy", "cursor-agent"):  # the level is part of the launched id
                    assert token in canon and block["cli"] in canon[token]["runtimes"], (entry["id"], token)


def test_canon_covers_the_model_of_every_launchable_roster_entry():
    roster = yaml.safe_load((REPO / "roster.yaml").read_text(encoding="utf-8"))["models"]
    for entry in roster:
        if entry.get("available") is False or not entry.get("launch"):
            continue
        found = re.search(r"(?:--model|-m)[ =](\S+)", entry["launch"])
        if found:
            assert found.group(1) in _canon(), (entry["id"], found.group(1))


def test_canon_covers_every_hw_run_model_of_the_roster():
    roster = yaml.safe_load((REPO / "roster.yaml").read_text(encoding="utf-8"))["models"]
    canon = _canon()
    for entry in roster:
        block = entry.get("hw_run") or {}
        for key, spec in (block.get("models") or {}).items():
            mid = (spec or {}).get("id", key)
            assert mid in canon and block["cli"] in canon[mid]["runtimes"], (entry["id"], mid)


def test_no_model_names_in_code():
    """Имена моделей живут в данных (models.yaml, roster.yaml), не в коде."""
    # claude- — с именем модели (opus/sonnet/haiku): сам флаг --claude-worker-reason (ADR 0004)
    # называет программу, не модель
    pattern = re.compile(r"gpt-|glm|kimi|terra|claude-(?:opus|sonnet|haiku)|gemini-", re.I)
    for rel in ("orchestration/model_registry.py", "tools/hw-run/hw_run.py",
                "orchestration/jev/dispatch.py", "tools/hw-run/wrap/hw_run_courier.py", "bin/horcachat"):
        hits = [l for l in (REPO / rel).read_text(encoding="utf-8").splitlines()
                if pattern.search(l) and not l.lstrip().startswith("#")]
        assert not hits, (rel, hits[:3])


# --- семейства моделей: один разворот рецептов для запуска и для семейств (контракт, ADR 0002) ---

FAMILIES_SEED = """\
models:
  test-live-a:
    runtimes: [pi]
families:
  probe-family:
    latest: probe-line-1
    recipes:
      pi:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: low, high: high}
            default_effort: high
      opencode2:
        default_model: prov/{latest}
        models:
          'prov/{latest}': {}
    speeds: [fast]
  helper-family:
    latest: helper-line-1
    recipes:
      agy:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {high: '{latest}-high'}
            default_effort: high
"""


def _families_registry(tmp_path, monkeypatch, text=FAMILIES_SEED):
    path = tmp_path / "models.yaml"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(path))
    return path


def test_family_of_model_follows_the_launch_expansion(tmp_path, monkeypatch):
    """family_of_model — по тому же развороту, каким _load объявляет id реестру: ключ (с {latest}),
    id уровней agy/cursor-agent, варианты скорости opencode2. Токен усилия — не id модели."""
    _families_registry(tmp_path, monkeypatch)
    index = mr.families_by_model()
    assert set(index) == {"probe-line-1", "prov/probe-line-1", "prov/probe-line-1-fast",
                          "helper-line-1", "helper-line-1-high"}
    assert set(index) == set(mr._load()) - {"test-live-a"}  # запись вне рецептов семейства не даёт
    assert mr.family_of_model("probe-line-1", index) == {"probe-family"}
    assert mr.family_of_model("prov/probe-line-1-fast") == {"probe-family"}
    assert mr.family_of_model("helper-line-1-high") == {"helper-family"}
    assert mr.family_of_model("high") == frozenset()  # токен усилия pi — не модель
    assert mr.family_of_model("probe-model-x") == frozenset() and mr.family_of_model(None) == frozenset()


def test_family_uses_bring_the_families_of_the_model_it_writes_with(tmp_path, monkeypatch):
    """uses: оркестратор пишет код другой моделью — его id относится к обоим семействам; неизвестное
    имя в uses — отказ реестра, а не тихое отсутствие."""
    seed = FAMILIES_SEED.replace(
        "families:\n",
        "families:\n  probe-orch:\n    latest: probe-orch-1\n    uses: [helper-family]\n    recipes:\n"
        "      agy:\n        default_model: '{latest}'\n        models:\n          '{latest}': {}\n", 1)
    _families_registry(tmp_path, monkeypatch, seed)
    assert mr.family_of_model("probe-orch-1") == {"probe-orch", "helper-family"}
    assert mr.family_of_model("helper-line-1-high") == {"helper-family"}  # uses — не в обе стороны
    _families_registry(tmp_path, monkeypatch, seed.replace("uses: [helper-family]", "uses: [fictional-family]"))
    with pytest.raises(mr.RegistryError, match="uses"):
        mr.families_by_model()


def test_canon_every_recipe_id_has_a_family_and_the_orchestrator_keeps_its_code_writer(monkeypatch):
    monkeypatch.delenv("HW_MODEL_REGISTRY", raising=False)
    families = yaml.safe_load((REPO / "models.yaml").read_text(encoding="utf-8"))["families"]
    index = mr.families_by_model()
    assert set(index) <= set(mr._load()) and all(index.values())
    orchestrator = families["orch-argon"]
    latest = orchestrator["latest"]
    head = orchestrator["recipes"]["agy"]["default_model"].format(latest=latest)
    assert index[head] == {"orch-argon", "hydrogen", "argon"}  # Argon планирует, Hydrogen пишет код
    assert mr.family_of_model("high") == frozenset()


def test_cursor_display_vendor_of_sonnet_medium_and_grok_low(monkeypatch):
    monkeypatch.delenv("HW_MODEL_REGISTRY", raising=False)
    assert mr.vendor_of_model("Claude Sonnet 5.5 300K Medium") == {"claude"}
    assert mr.vendor_of_model("Grok 4.7 256K Low") == {"grok"}


def test_cursor_display_list_names_every_exact_spelling(monkeypatch):
    monkeypatch.delenv("HW_MODEL_REGISTRY", raising=False)
    assert mr.vendor_of_model("Grok 4.7 256K High") == {"grok"}
    assert mr.vendor_of_model("Grok 4.7 High") == {"grok"}
    assert mr.vendor_of_model("Grok 4.7 high") == frozenset()  # совпадение точное
    assert mr.vendor_of_model("Grok 4.7 High ") == frozenset()


def test_vendor_of_model_and_canon_families(monkeypatch):
    monkeypatch.delenv("HW_MODEL_REGISTRY", raising=False)
    assert {"gpt", "gemini", "claude", "glm", "deepseek", "grok"} <= mr.vendor_families()
    vendors = mr.vendor_families_by_model()
    assert vendors == {mid: mr.vendor_of_model(mid, vendors) for mid in vendors}
    assert mr.vendor_of_model("gemini-4-neon-high") == {"gemini"}
    assert mr.vendor_of_model("gemini-4-carbon-high") == {"gemini"}
    assert mr.vendor_of_model("gemini-pro-orchestrator-neon") == {"gemini"}
    assert mr.vendor_of_model("gemini-pro-orchestrator") == {"gemini"}
    assert mr.vendor_of_model("gemini-pro-orchestrator-argon") == {"gemini"}
    assert mr.vendor_of_model("gemini-pro-orchestrator-g1-pro") == {"gemini"}
    assert mr.vendor_of_model("claude-opus-5-5-high") == {"claude"}
    assert mr.vendor_of_model("claude-sonnet-5-5-high") == {"claude"}
    assert mr.vendor_of_model("gpt-6.2-sol") == {"gpt"}
    assert mr.vendor_of_model("gpt-6-astra") == {"gpt"}
    assert mr.vendor_of_model("gpt-6.1-terra") == {"gpt"}
    assert mr.vendor_of_model("zai-coding-plan/glm-5.4") == {"glm"}
    assert mr.vendor_of_model("opencode/deepseek-v4.1-flash-free") == {"deepseek"}
    assert mr.vendor_of_model("grok-4.7") == {"grok"}
    assert mr.vendor_of_model("not-a-model") == frozenset()
    assert mr.vendor_of_model(None) == frozenset()

    data = yaml.safe_load((REPO / "models.yaml").read_text(encoding="utf-8"))
    for name, block in data["families"].items():
        assert isinstance(block.get("vendor"), str) and block["vendor"], f"{name} missing vendor"
    for mid in ("gemini-4-neon-high", "gemini-4-carbon-high", "gemini-pro-orchestrator-neon",
                "gemini-pro-orchestrator", "gemini-pro-orchestrator-argon",
                "claude-opus-5-5-high", "claude-sonnet-5-5-high"):
        mr.check(mid, "agy")
