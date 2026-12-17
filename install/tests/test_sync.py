import json
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import instructions as I
from instructions import INTERCHANGE_FILE, MARKER_KEY, MATRIX, STATE_FILE, InstructionsError, canon_path, sync, sync_rows
from test_matrix import CANON_TEXT, make_roots


def row(harness):
    return next(item for item in MATRIX if item.harness == harness)


def only(root, home, harness, **kwargs):
    return sync([harness], root=root, home=home, **kwargs)


def test_instructions_sync_refuses_without_canon(tmp_path):
    root, home = make_roots(tmp_path); canon_path(root).unlink()
    assert "CANON.md" in only(root, home, "zcode")["refused"][0]["reason"]


def test_instructions_sync_new_file_creates_with_marker(tmp_path):
    root, home = make_roots(tmp_path); assert not only(root, home, "zcode")["refused"]
    text = (home / ".zcode/AGENTS.md").read_text()
    assert text.startswith(f"<!-- {MARKER_KEY}") and "1c-canonical-kernel-sentinel" in text


def test_instructions_sync_refuses_unmarked_existing_without_adopt(tmp_path):
    root, home = make_roots(tmp_path); target = home / ".claude/CLAUDE.md"; target.write_text("manual\n")
    assert "маркера" in only(root, home, "claude")["refused"][0]["reason"] and target.read_text() == "manual\n"


def test_instructions_sync_adopt_backs_up_and_writes(tmp_path):
    root, home = make_roots(tmp_path); target = home / ".claude/CLAUDE.md"; target.write_text("manual\n")
    assert not only(root, home, "claude", adopt=True)["refused"]
    backup = next(target.parent.glob("CLAUDE.md.contour-bak-*")); record = json.loads((root / STATE_FILE).read_text())["last_generated"][str(target)]
    assert backup.read_text() == "manual\n" and record["backup"] == str(backup) and not record["created"]
    assert target.read_text().splitlines()[2] == f"@{canon_path(root)}"


def test_instructions_sync_refuses_manual_edit_of_owned_file(tmp_path):
    root, home = make_roots(tmp_path); only(root, home, "zcode"); target = home / ".zcode/AGENTS.md"; target.write_text(target.read_text() + "manual\n")
    assert "ручная правка" in only(root, home, "zcode")["refused"][0]["reason"]


def test_instructions_sync_refuses_symlink_target(tmp_path):
    root, home = make_roots(tmp_path); target = home / ".zcode/AGENTS.md"; real = tmp_path / "real"; real.write_text("x"); target.symlink_to(real)
    assert "симлинк" in only(root, home, "zcode")["refused"][0]["reason"]


def test_instructions_sync_atomic_no_tmp_left(tmp_path):
    root, home = make_roots(tmp_path); only(root, home, "zcode")
    assert not list(home.glob("**/*.contour-tmp-*"))


def test_instructions_sync_opencode_json_instructions_array(tmp_path):
    root, home = make_roots(tmp_path); cfg = home / ".config/opencode/opencode.json"; cfg.write_text('{"model":"m"}')
    report = sync_rows([replace(row("opencode"), verified=True)], adopt=True, root=root, home=home)[0]
    data = json.loads(cfg.read_text())
    assert not report["refused"] and data["model"] == "m" and data["instructions"] == [str(canon_path(root))]
    cfg.write_text(json.dumps({"model": "m", "instructions": ["/чужой/путь.md"]}))
    refused = sync_rows([replace(row("opencode"), verified=True)], adopt=False, root=root, home=home)[0]
    assert "занят" in refused["refused"][0]["reason"]


def test_instructions_sync_opencode_rejects_wrong_type_instructions(tmp_path):
    root, home = make_roots(tmp_path); (home / ".config/opencode/opencode.json").write_text('{"instructions":42}')
    assert "массивом строк" in sync_rows([replace(row("opencode"), verified=True)], adopt=True, root=root, home=home)[0]["refused"][0]["reason"]
    (home / ".config/opencode/opencode.json").write_text('{"instructions":["ok",7]}')
    assert "массивом строк" in sync_rows([replace(row("opencode"), verified=True)], adopt=True, root=root, home=home)[0]["refused"][0]["reason"]


def test_instructions_sync_opencode_neutralizes_global_agents_md(tmp_path):
    root, home = make_roots(tmp_path); agents = home / ".config/opencode/AGENTS.md"; agents.write_text("old\n")
    assert not sync_rows([replace(row("opencode"), verified=True)], adopt=True, root=root, home=home)[0]["refused"]
    text = agents.read_text()
    assert MARKER_KEY in text and "old" not in text and CANON_TEXT.rstrip("\n") not in text and next(agents.parent.glob("AGENTS.md.contour-bak-*"))


def test_instructions_sync_opencode_refusal_no_partial_writes(tmp_path):
    root, home = make_roots(tmp_path); cfg = home / ".config/opencode/opencode.json"; cfg.write_text('{"model":"m"}'); before = cfg.read_text(); (home / ".config/opencode/AGENTS.md").write_text("old")
    assert sync_rows([replace(row("opencode"), verified=True)], adopt=False, root=root, home=home)[0]["refused"] and cfg.read_text() == before


def test_instructions_sync_opencode_fault_on_second_write_compensated(tmp_path, monkeypatch):
    root, home = make_roots(tmp_path); cfg = home / ".config/opencode/opencode.json"; cfg.write_text('{"model":"m"}'); before = cfg.read_text(); (home / ".config/opencode/AGENTS.md").write_text("old")
    real, calls = I._atomic_write, {"n": 0}
    def flaky(path, payload, **kwargs):
        calls["n"] += 1
        if calls["n"] == 4: raise OSError("injected")
        return real(path, payload, **kwargs)
    monkeypatch.setattr(I, "_atomic_write", flaky); report = sync_rows([replace(row("opencode"), verified=True)], adopt=True, root=root, home=home)[0]
    assert report["refused"] and cfg.read_text() == before and (root / ".contour-journal.json").exists()
    monkeypatch.setattr(I, "_atomic_write", real)
    assert not sync_rows([replace(row("opencode"), verified=True)], adopt=True, root=root, home=home)[0]["refused"]
    assert not (root / ".contour-journal.json").exists()


def test_instructions_sync_state_survives_row_failure(tmp_path, monkeypatch):
    root, home = make_roots(tmp_path); (home / ".claude/CLAUDE.md").write_text("manual")
    real = I._atomic_write
    monkeypatch.setattr(I, "_atomic_write", lambda path, payload, **kw: (_ for _ in ()).throw(OSError("injected")) if "zcode" in str(path) else real(path, payload, **kw))
    sync(["claude", "zcode"], adopt=True, root=root, home=home)
    assert str(home / ".claude/CLAUDE.md") in json.loads((root / STATE_FILE).read_text())["last_generated"]


def test_instructions_sync_state_lock_barriers_two_writers(tmp_path):
    root, home = make_roots(tmp_path); only(root, home, "zcode"); (home / ".claude/CLAUDE.md").write_text("manual")
    stale = I._state_load(root)
    only(root, home, "claude", adopt=True)
    codex = row("codex"); payload, _ = I.compose(codex, root); codex_target = str(home / ".codex/AGENTS.md")
    stale["last_generated"][codex_target] = {"sha": I.content_hash(payload), "created": True, "backup": None}
    I._state_update(root, lambda fresh: fresh["last_generated"].update({codex_target: stale["last_generated"][codex_target]}))
    state = json.loads((root / STATE_FILE).read_text())
    assert str(home / ".claude/CLAUDE.md") in state["last_generated"] and codex_target in state["last_generated"] and str(home / ".zcode/AGENTS.md") in state["last_generated"]


def test_instructions_sync_project_wrapper_refuses_without_agents(tmp_path):
    root, home = make_roots(tmp_path); shutil.rmtree(home); home.mkdir(); repo = tmp_path / "repo"; repo.mkdir()
    assert "AGENTS.md" in sync(project=repo, root=root, home=home)["refused"][0]["reason"]


def test_instructions_sync_project_wrapper_writes_at_agents(tmp_path):
    root, home = make_roots(tmp_path); shutil.rmtree(home); home.mkdir(); repo = tmp_path / "repo"; (repo / ".agents/adapters").mkdir(parents=True); (repo / "AGENTS.md").write_text("native"); (repo / ".agents/adapters/claude.md").write_text("delta")
    sync(project=repo, root=root, home=home)
    wrapper = (repo / "CLAUDE.md").read_text()
    assert f"@{repo / 'AGENTS.md'}" in wrapper and f"@{repo / '.agents/adapters/claude.md'}" in wrapper and MARKER_KEY in wrapper


def test_instructions_sync_never_generates_project_agents_md(tmp_path):
    root, home = make_roots(tmp_path); repo = tmp_path / "repo"; repo.mkdir(); sync(project=repo, root=root, home=home)
    assert not (repo / "AGENTS.md").exists() and not (repo / "CLAUDE.md").exists()


def test_instructions_sync_wrapper_follows_canon_changes(tmp_path):
    root, home = make_roots(tmp_path); shutil.rmtree(home); home.mkdir(); repo = tmp_path / "repo"; repo.mkdir(); (repo / "AGENTS.md").write_text("native"); sync(project=repo, root=root, home=home); canon_path(root).write_text(CANON_TEXT + "new\n")
    assert not sync(project=repo, root=root, home=home)["refused"]


def test_instructions_sync_wrapper_manual_edit_refused(tmp_path):
    root, home = make_roots(tmp_path); shutil.rmtree(home); home.mkdir(); repo = tmp_path / "repo"; repo.mkdir(); (repo / "AGENTS.md").write_text("native"); sync(project=repo, root=root, home=home); path = repo / "CLAUDE.md"; path.write_text(path.read_text() + "manual")
    assert "ручная правка" in sync(project=repo, root=root, home=home)["refused"][0]["reason"]


def test_instructions_sync_marker_without_state_adopt_recovers(tmp_path):
    root, home = make_roots(tmp_path); only(root, home, "zcode"); (root / STATE_FILE).unlink(); canon_path(root).write_text(CANON_TEXT + "new\n"); target = home / ".zcode/AGENTS.md"; before = target.read_text()
    report = only(root, home, "zcode")
    assert report["refused"] and "записи состояния нет" in report["refused"][0]["reason"] and target.read_text() == before
    assert not only(root, home, "zcode", adopt=True)["refused"] and list(target.parent.glob("AGENTS.md.contour-bak-*"))


def test_instructions_sync_phase_b_rows_skipped_with_report(tmp_path):
    root, home = make_roots(tmp_path); shutil.rmtree(home); home.mkdir(); (home / ".grok").mkdir(); (home / ".cursor").mkdir()
    report = sync(root=root, home=home); reasons = {item["harness"]: item["reason"] for item in report["skipped"]}
    assert report["synced"] == [] and report["refused"] == [] and "Фаза B" in reasons["grok"] and "Фаза B" in reasons["cursor"] and not (home / ".grok/AGENTS.md").exists()


def test_instructions_sync_only_detected_harnesses(tmp_path):
    root, home = make_roots(tmp_path); (home / ".zcode").rmdir(); assert "zcode" not in {item["harness"] for item in sync(root=root, home=home)["synced"]}


def test_instructions_sync_refuses_unverified_row(tmp_path):
    root, home = make_roots(tmp_path); assert sync(["opencode"], root=root, home=home)["refused"][0]["reason"].startswith("механизм не подтверждён")


def test_instructions_sync_state_and_interchange_intervals(tmp_path):
    root, home = make_roots(tmp_path); only(root, home, "zcode"); canon_path(root).write_text(CANON_TEXT + "new\n"); only(root, home, "zcode")
    history = json.loads((root / INTERCHANGE_FILE).read_text())["harnesses"]["zcode"]; assert len(history) == 2 and history[1]["from"] > history[0]["from"]


def test_instructions_sync_interchange_merge_no_deletion(tmp_path):
    root, home = make_roots(tmp_path); only(root, home, "zcode"); only(root, home, "codex")
    assert set(json.loads((root / INTERCHANGE_FILE).read_text())["harnesses"]) == {"zcode", "codex"}


def test_instructions_sync_live_adopt_requires_readiness_artifact(tmp_path, monkeypatch):
    """Sol-P1 (перепроверка 3): гейт - owner-approved readiness-артефакт (хэши + разделы),
    не «отсутствие TODO»: одна удалённая строка-заглушка канал не открывает."""
    root, home = make_roots(tmp_path); monkeypatch.setattr(Path, "home", lambda: home)
    with pytest.raises(InstructionsError) as error:
        only(root, home, "zcode", adopt=True)
    assert "readiness" in str(error.value)
    _write_readiness(root); canon_path(root).write_text(FULL_CANON + "changed\n")
    with pytest.raises(InstructionsError) as error:
        only(root, home, "zcode", adopt=True)
    assert "canon_sha256" in str(error.value)
    _write_readiness(root, approved=False)
    with pytest.raises(InstructionsError) as error:
        only(root, home, "zcode", adopt=True)
    assert "approved_by" in str(error.value)
    _write_readiness(root, canon_text="# CANON без разделов\n")  # раздел заявлен, в CANON отсутствует
    with pytest.raises(InstructionsError) as error:
        only(root, home, "zcode", adopt=True)
    assert "обязательный раздел отсутствует" in str(error.value) and not (home / ".zcode/AGENTS.md").exists()
    # Sol-P4: полнота из КОДА - пустые/неполные списки артефакта не проходят
    _write_readiness(root, sections=())
    with pytest.raises(InstructionsError) as error:
        only(root, home, "zcode", adopt=True)
    assert "required_sections пуст" in str(error.value)
    _write_readiness(root, sections=REQ_SECTIONS[:2])
    with pytest.raises(InstructionsError) as error:
        only(root, home, "zcode", adopt=True)
    assert "обязательный раздел кода не заявлен" in str(error.value)
    _write_readiness(root, adapters=("claude", "codex"))
    with pytest.raises(InstructionsError) as error:
        only(root, home, "zcode", adopt=True)
    assert "обязательный adapter не заявлен" in str(error.value)
    _write_readiness(root, extra_adapter="rogue")
    with pytest.raises(InstructionsError) as error:
        only(root, home, "zcode", adopt=True)
    assert "adapter без хэша" in str(error.value) and not (home / ".zcode/AGENTS.md").exists()
    (root / "adapters" / "rogue.md").unlink()
    _write_readiness(root); assert not only(root, home, "zcode", adopt=True)["refused"]
    root2, home2 = make_roots(tmp_path / "tmp-run"); assert not only(root2, home2, "zcode")["refused"]


def test_canon_ready_empty_canon_rejected(tmp_path):
    """A2.1 (перепроверка Sol 5): пустой CANON с формально подписанным артефактом - не готов."""
    root, _ = make_roots(tmp_path)
    _write_readiness(root, canon_text="")
    ok, why = I.canon_ready(root)
    assert ok is False and "обязательный раздел отсутствует" in why


def test_instructions_sync_dry_run_writes_nothing(tmp_path):
    root, home = make_roots(tmp_path); report = only(root, home, "zcode", dry_run=True)
    assert report["synced"][0]["dry_run"] and not (home / ".zcode/AGENTS.md").exists() and not (root / STATE_FILE).exists()


def test_instructions_sync_probe_and_rollback(tmp_path):
    root, home = make_roots(tmp_path); agents = home / ".config/opencode/AGENTS.md"; agents.write_text("old")
    cfg = home / ".config/opencode/opencode.json"; assert "probe" in only(root, home, "opencode", probe=True) and MARKER_KEY in agents.read_text()
    assert only(root, home, "opencode", probe_rollback=True)["restored"] and agents.read_text() == "old" and "instructions" not in json.loads(cfg.read_text())


FULL_CANON = "# CANON (1c-canonical-kernel-sentinel)\n\n## Рабочий цикл\n\nЯдро.\n\n## Язык и стиль\n\nКоротко.\n\n## Запреты\n\nСекретов нет.\n"
REQ_SECTIONS = ("## Рабочий цикл", "## Язык и стиль", "## Запреты")


def _write_readiness(root, canon_text=None, sections=REQ_SECTIONS, approved=True, adapters=None, extra_adapter=None):
    import hashlib
    canon = FULL_CANON if canon_text is None else canon_text
    canon_path(root).write_text(canon)
    adapters_dir = root / "adapters"; adapters_dir.mkdir(exist_ok=True)
    ad = {}
    for name in (adapters if adapters is not None else I.REQUIRED_ADAPTERS):
        f = adapters_dir / f"{name}.md"
        if not f.exists():
            f.write_text(f"# delta {name}\n")
        ad[name] = hashlib.sha256(f.read_bytes()).hexdigest()
    if extra_adapter is not None:
        (adapters_dir / f"{extra_adapter}.md").write_text("# вне артефакта\n")  # есть на диске, не захэширован
    artifact = {"canon_sha256": hashlib.sha256(canon.encode()).hexdigest(), "adapters_sha256": ad, "required_sections": list(sections)}
    if approved:
        artifact.update({"approved_by": "owner", "approved_at": "2026-09-04T00:00:00+00:00"})
    (root / "CANON.readiness.json").write_text(json.dumps(artifact, ensure_ascii=False))


def test_sync_canon_pointer_accepts_blessed_truthsource_target(tmp_path):
    root, home = make_roots(tmp_path)
    canon_path(root).write_bytes(I.CANON_POINTER_MARK)
    truth = home / "truthsource"
    truth.mkdir()
    source = truth / "AGENTS.md"
    source.write_text("rules\n")
    target = home / ".zcode" / "AGENTS.md"
    target.symlink_to(source)
    connection = home / ".truthsource" / "connection.json"
    connection.parent.mkdir()
    connection.write_text(json.dumps({"repository": str(truth), "links": {str(target): str(source)}}))
    report = only(root, home, "zcode")
    assert not report["refused"] and report["synced"]
    assert target.is_symlink() and target.read_text() == "rules\n"


def test_instructions_sync_refuses_canon_pointer(tmp_path):
    # 03.10: CANON.md стал указателем на TruthSource; sync не ставит инструкции из одного указателя.
    root, home = make_roots(tmp_path)
    canon_path(root).write_text("<!-- 1c-canonical-kernel-sentinel -->\n<!-- canon-pointer: rules live in TruthSource -->\n# CANON\n")
    with pytest.raises(InstructionsError, match="указатель"):
        I.compose(row("zcode"), root)
    result = only(root, home, "zcode")
    assert "указатель" in result["refused"][0]["reason"]
    assert not (home / ".zcode/AGENTS.md").exists()
