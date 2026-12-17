import json

from instructions import CANON_POINTER_MARK, check, sync


def test_antigravity_sync_and_character_limit(tmp_path):
    root = tmp_path / "root"
    home = tmp_path / "home"
    root.mkdir()
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (root / "CANON.md").write_text("# CANON\n")
    report = sync(["antigravity"], root=root, home=home)
    assert not report["refused"] and report["synced"]
    assert next(t for t in check(root=root, home=home)["targets"] if t["harness"] == "antigravity")["status"] == "ok"
    (root / "CANON.md").write_text("Ж" * 12001)
    report = sync(["antigravity"], root=root, home=home)
    assert report["refused"] and "12000" in report["refused"][0]["reason"]
    assert next(t for t in check(root=root, home=home)["targets"] if t["harness"] == "antigravity")["status"] == "limit"


def test_blessed_truthsource_gemini_link_respects_limit(tmp_path):
    root = tmp_path / "root"
    home = tmp_path / "home"
    source = tmp_path / "truthsource"
    target = source / "adapters/gemini/GEMINI.md"
    target.parent.mkdir(parents=True)
    target.write_text("good")
    root.mkdir()
    (root / "CANON.md").write_bytes(CANON_POINTER_MARK)
    (home / ".gemini/antigravity").mkdir(parents=True)
    link = home / ".gemini/GEMINI.md"
    link.symlink_to(target)
    (home / ".truthsource").mkdir()
    (home / ".truthsource/connection.json").write_text(json.dumps({"repository": str(source), "links": {str(link): str(target)}}))
    dry = sync(["antigravity"], root=root, home=home, dry_run=True)
    assert dry["synced"] and not dry["refused"]
    assert sync(["antigravity"], root=root, home=home)["synced"]
    assert next(t for t in check(root=root, home=home)["targets"] if t["harness"] == "antigravity")["status"] == "ok"
    target.write_text("Ж" * 12001)
    assert sync(["antigravity"], root=root, home=home, dry_run=True)["refused"]
    assert sync(["antigravity"], root=root, home=home)["refused"]
    assert next(t for t in check(root=root, home=home)["targets"] if t["harness"] == "antigravity")["status"] == "limit"
