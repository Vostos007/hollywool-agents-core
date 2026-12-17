import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from instructions import MARKER_KEY, MATRIX, check, check_golden, sync

from test_matrix import CANON_TEXT, make_roots


def synced_roots(tmp_path: Path, *, harnesses=("claude", "codex", "zcode")):
    root, home = make_roots(tmp_path)
    (home / ".claude" / "CLAUDE.md").write_text("# ручное ядро\n")
    (home / ".codex" / "AGENTS.md").write_text("# ручное codex-ядро\n")
    (home / ".zcode" / "AGENTS.md").write_text("# ручное zcode-ядро\n")
    rep = sync(list(harnesses), adopt=True, root=root, home=home)
    assert rep["refused"] == []
    return root, home


def test_instructions_check_green_targets_and_incomplete_coverage(tmp_path):
    root, home = synced_roots(tmp_path)
    rep = check(root=root, home=home)
    statuses = {t["harness"]: t["status"] for t in rep["targets"]}
    assert statuses == {"claude": "ok", "codex": "ok", "zcode": "ok", "opencode": "unverified"}
    assert rep["golden_ok"] is True and rep["targets_ok"] is True
    assert rep["coverage_complete"] is False and rep["ok"] is False
    assert any("probe" in line for line in rep["out_of_control"])


def test_instructions_check_ok_only_on_complete_coverage(tmp_path):
    root, home = make_roots(tmp_path)  # только zcode на машине - и он подтверждён
    import shutil
    for d in (".claude", ".codex", ".config"):
        shutil.rmtree(home / d)
    rep = sync(["zcode"], root=root, home=home)
    assert rep["refused"] == []
    rep2 = check(root=root, home=home)
    assert rep2["targets_ok"] is True and rep2["coverage_complete"] is True and rep2["ok"] is True


def test_instructions_check_phase_b_rows_reported_out_of_control(tmp_path):
    root, home = synced_roots(tmp_path)
    (home / ".grok").mkdir()
    (home / ".cursor").mkdir()
    rep = check(root=root, home=home)
    assert "grok" not in {t["harness"] for t in rep["targets"]}  # не цель Фазы A
    assert any("grok" in line and "Фаза B" in line for line in rep["out_of_control"])
    assert not (home / ".grok" / "AGENTS.md").exists()


def test_instructions_check_missing_file_red(tmp_path):
    root, home = synced_roots(tmp_path)
    (home / ".zcode" / "AGENTS.md").unlink()
    rep = check(root=root, home=home)
    st = {t["harness"]: t["status"] for t in rep["targets"]}
    assert st["zcode"] == "missing" and rep["targets_ok"] is False


def test_instructions_check_manual_edit_red(tmp_path):
    root, home = synced_roots(tmp_path)
    target = home / ".zcode" / "AGENTS.md"
    target.write_text(target.read_text() + "ручная правка\n")
    rep = check(root=root, home=home)
    st = {t["harness"]: t["status"] for t in rep["targets"]}
    assert st["zcode"] == "manual_edit"


def test_instructions_check_stale_after_canon_change(tmp_path):
    root, home = synced_roots(tmp_path)
    (root / "CANON.md").write_text(CANON_TEXT + "новый пункт канона\n")
    rep = check(root=root, home=home)
    st = {t["harness"]: t["status"] for t in rep["targets"]}
    assert st["zcode"] == "stale" and st["codex"] == "stale"
    assert rep["targets_ok"] is False


def test_instructions_check_limit_violation_red(tmp_path):
    root, home = synced_roots(tmp_path)
    (root / "CANON.md").write_text("b" * 33000 + "\n")
    rep = check(root=root, home=home)
    st = {t["harness"]: t["status"] for t in rep["targets"]}
    assert st["codex"] == "limit" and st["zcode"] == "stale"  # zcode без лимита: честное устаревание


def test_instructions_check_golden_counts_occurrences(tmp_path):
    """Sol-P1: два канона в одном файле - красный (счёт вхождений, не файлов)."""
    root, home = synced_roots(tmp_path)
    target = home / ".zcode" / "AGENTS.md"
    text = target.read_text()
    target.write_text(text + text)
    rep = check(root=root, home=home)
    assert rep["golden"]["zcode"]["once"] is False


def test_instructions_check_mandatory_reader_set_uncontrolled_red(tmp_path):
    """Sol-P1: любой ненейтрализованный ОБЯЗАТЕЛЬНЫЙ файл reader-set - красный, независимо от текста
    (старая немаркированная копия не проходит молча)."""
    root, home = synced_roots(tmp_path)
    # opencode (verified через replace, как в sync-тестах): глобальная копия AGENTS.md
    # обязательна в наборе загрузчика и не нейтрализована - старая копия, красный
    from dataclasses import replace as _r
    from instructions import sync_rows
    (home / ".config" / "opencode" / "opencode.json").write_text('{"model": "m"}\n')
    (home / ".config" / "opencode" / "AGENTS.md").write_text("# старые глобальные правила opencode\n")
    oc = _r(next(r for r in MATRIX if r.harness == "opencode"), verified=True)
    assert sync_rows([oc], adopt=True, root=root, home=home)[0]["refused"] == []
    (home / ".config" / "opencode" / "AGENTS.md").write_text("# снова старая копия\n")  # сломали нейтрализацию
    rep = check(root=root, home=home)
    files = rep["golden"].get("opencode", {})
    assert files.get("once") is False
    assert any("вне контроля контура" in f for f in files.get("canon_files", []))
    # claude: обёртка без маркера - красный обязательный файл
    (home / ".claude" / "CLAUDE.md").write_text("# ручное ядро без маркера\n")
    rep2 = check(root=root, home=home)
    assert rep2["golden"]["claude"]["once"] is False


def test_instructions_check_neutralized_stub_verified_by_sha(tmp_path):
    """Sol-P1: нейтрализованная заглушка сверяется по ожидаемому SHA (правлена - красный)."""
    root, home = make_roots(tmp_path)
    import shutil
    from dataclasses import replace as _r
    for d in (".claude", ".codex", ".zcode"):
        shutil.rmtree(home / d)
    (home / ".config" / "opencode" / "AGENTS.md").write_text("# прежние правила\n")
    oc = _r(next(r for r in MATRIX if r.harness == "opencode"), verified=True)
    from instructions import sync_rows
    rep = sync_rows([oc], adopt=True, root=root, home=home)[0]
    assert rep["refused"] == []
    good = check(root=root, home=home)
    assert good["golden"]["opencode"]["once"] is True  # корректная заглушка - ок
    stub = home / ".config" / "opencode" / "AGENTS.md"
    stub.write_text(stub.read_text() + "\nправка заглушки\n")
    bad = check(root=root, home=home)
    assert bad["golden"]["opencode"]["once"] is False
    assert any("не совпадает с ожидаемым SHA" in f for f in bad["golden"]["opencode"]["canon_files"])


def test_instructions_check_out_of_control_report(tmp_path):
    root, home = synced_roots(tmp_path)
    rep = check(root=root, home=home)
    joined = "\n".join(rep["out_of_control"])
    assert "Copilot organization instructions" in joined


def test_instructions_check_reminds_restart_after_sync(tmp_path):
    root, home = synced_roots(tmp_path)
    rep = check(root=root, home=home)
    assert rep["restart_reminder"] is True
    rep2 = check(root=root, home=home)
    assert rep2["restart_reminder"] is False
    sync(["zcode"], root=root, home=home)
    state_path = root / ".contour-state.json"
    state = json.loads(state_path.read_text())
    state["synced_at"] = "2030-01-01T00:00:00+00:00"
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    rep3 = check(root=root, home=home)
    assert rep3["restart_reminder"] is True


# --- TruthSource-симлинки обязательных загрузчиков (06.09, наряд registry-truthsource) ---

def _make_truthsource(home: Path) -> Path:
    ts = home / "ts-root"
    (ts / "adapters" / "zcode").mkdir(parents=True)
    (ts / "adapters" / "zcode" / "AGENTS.md").write_text("# адаптер zcode из TruthSource\n")
    (ts / "README.md").write_text("мусор внутри TruthSource\n")
    return ts


def _connect_truthsource(home: Path, ts: Path, links: dict) -> None:
    (home / ".truthsource").mkdir(exist_ok=True)
    (home / ".truthsource" / "connection.json").write_text(
        json.dumps({"repository": str(ts), "links": links})
    )


def test_golden_accepts_blessed_truthsource_symlink(tmp_path):
    """Симлинк, благословленный подключением TruthSource, - не «чужой файл»."""
    root, home = make_roots(tmp_path)
    ts = _make_truthsource(home)
    target = ts / "adapters" / "zcode" / "AGENTS.md"
    zt = home / ".zcode" / "AGENTS.md"
    _connect_truthsource(home, ts, {str(zt): str(target)})
    zt.unlink(missing_ok=True)
    zt.symlink_to(target)
    rep = check_golden(root, home)
    assert rep["zcode"] == {"canon_files": [], "once": True}


def test_golden_truthsource_symlink_abroad_stays_red(tmp_path):
    """Симлинк наружу TruthSource - красный с прежним текстом."""
    root, home = make_roots(tmp_path)
    ts = _make_truthsource(home)
    zt = home / ".zcode" / "AGENTS.md"
    _connect_truthsource(home, ts, {str(zt): str(ts / "adapters" / "zcode" / "AGENTS.md")})
    foreign = tmp_path / "чужой.md"
    foreign.write_text("# чужой файл\n")
    zt.unlink(missing_ok=True)
    zt.symlink_to(foreign)
    rep = check_golden(root, home)
    assert rep["zcode"]["once"] is False
    assert any("вне контроля контура" in f for f in rep["zcode"]["canon_files"])


def test_golden_truthsource_symlink_to_garbage_inside_red(tmp_path):
    """Ссылка на мусор ВНУТРИ TruthSource (не объявленная цель) - красная."""
    root, home = make_roots(tmp_path)
    ts = _make_truthsource(home)
    zt = home / ".zcode" / "AGENTS.md"
    _connect_truthsource(home, ts, {str(zt): str(ts / "adapters" / "zcode" / "AGENTS.md")})
    zt.unlink(missing_ok=True)
    zt.symlink_to(ts / "README.md")
    rep = check_golden(root, home)
    assert rep["zcode"]["once"] is False
    assert any("вне контроля контура" in f for f in rep["zcode"]["canon_files"])


def test_golden_truthsource_symlink_without_connection_red(tmp_path):
    """Симлинк без подключённого TruthSource - красный (fail-closed)."""
    root, home = make_roots(tmp_path)
    ts = _make_truthsource(home)
    zt = home / ".zcode" / "AGENTS.md"
    zt.unlink(missing_ok=True)
    zt.symlink_to(ts / "adapters" / "zcode" / "AGENTS.md")
    rep = check_golden(root, home)
    assert rep["zcode"]["once"] is False
    assert any("вне контроля контура" in f for f in rep["zcode"]["canon_files"])


def test_golden_blessed_row_flags_stale_canon_leftover(tmp_path):
    """Благословленная строка + остаток старой копии с каноном - красная:
    канал закрыт, любое вхождение канона - остаток, а не единственный экземпляр."""
    root, home = make_roots(tmp_path)
    ts = home / "ts-root"
    (ts / "adapters" / "claude").mkdir(parents=True)
    stale = home / "stale-copy.md"
    stale.write_text(CANON_TEXT)
    adapter = ts / "adapters" / "claude" / "CLAUDE.md"
    adapter.write_text(f"# адаптер claude из TruthSource\n@{stale}\n")
    main = home / ".claude" / "CLAUDE.md"
    _connect_truthsource(home, ts, {str(main): str(adapter)})
    main.unlink(missing_ok=True)
    main.symlink_to(adapter)
    rep = check_golden(root, home)
    assert rep["claude"]["once"] is False


def test_target_check_accepts_blessed_truthsource_symlink(tmp_path):
    """Цель-симлинк TruthSource без маркера contour - ok, не «unmarked»."""
    root, home = make_roots(tmp_path)
    ts = _make_truthsource(home)
    target = ts / "adapters" / "zcode" / "AGENTS.md"
    zt = home / ".zcode" / "AGENTS.md"
    _connect_truthsource(home, ts, {str(zt): str(target)})
    zt.unlink(missing_ok=True)
    zt.symlink_to(target)
    rep = check(root=root, home=home)
    st = {t["harness"]: t["status"] for t in rep["targets"]}
    assert st["zcode"] == "ok"


def test_target_check_truthsource_symlink_abroad_unmarked(tmp_path):
    """Цель-симлинк наружу TruthSource - прежний «unmarked», не ok."""
    root, home = make_roots(tmp_path)
    ts = _make_truthsource(home)
    zt = home / ".zcode" / "AGENTS.md"
    _connect_truthsource(home, ts, {str(zt): str(ts / "adapters" / "zcode" / "AGENTS.md")})
    foreign = tmp_path / "чужой.md"
    foreign.write_text("# чужой файл\n")
    zt.unlink(missing_ok=True)
    zt.symlink_to(foreign)
    rep = check(root=root, home=home)
    st = {t["harness"]: t["status"] for t in rep["targets"]}
    assert st["zcode"] == "unmarked"
