"""Утренние страницы: поведение снаружи — какие файлы появились и был ли сигнал.

Запускает команду как чёрный ящик (subprocess) против фикстуры состояния
hw-run (задания за сутки) и hw-board (сессии) и проверяет только итог на
диске: страницы Markdown и файл-сигнал ALERT. Внутренности модуля не тестируются.
"""
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MORNING_REPORT = ROOT / "tools" / "morning_report.py"

NOW = 1795000000.0                      # фиксированное утро: «сейчас» для прогона
WINDOW_H = 24
SHA = "a" * 40
REPO = "shopware"


def test_starting_job_is_reported_as_active(tmp_path):
    xdg, out = tmp_path / 'xdg', tmp_path / 'out'
    job = _job(xdg, 'job-preparing', 'claude:test', NOW - 5, state='starting')
    (job / 'result.json').unlink()
    done = _run(xdg, out)
    assert done.returncode == 0, done.stderr
    contents = '\n'.join(p.read_text() for p in out.glob('*.md'))
    assert 'ещё работает' in contents


def _rcpt(step, result=True):
    return {"step": step, "repo": REPO, "sha": SHA, "result": result}


def night_green():
    return {"repo": REPO, "sha": SHA, "observe": False,
            "steps": [_rcpt("backup"), _rcpt("full"), _rcpt("record")],
            "debt": [],
            "backlog": [f"{REPO}@{SHA}: ночной полный набор зелёный"],
            "would": []}


def night_red_rollback():
    return {"repo": REPO, "sha": SHA, "observe": False,
            "steps": [_rcpt("backup"), _rcpt("full", False),
                      _rcpt("repair", False), _rcpt("rollback"), _rcpt("record")],
            "debt": [{"repo": REPO, "sha": SHA}],
            "backlog": [f"{REPO}@{SHA}: полный набор красный, починка не удалась, откат выполнен"],
            "would": []}


def night_shop_down():
    out = night_red_rollback()
    out["shop_down"] = True
    return out


def _write_night(tmp_path, data, name="night.json"):
    p = tmp_path / name
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def _job(xdg, name, owner, started, status="ok", rc=0, reason=None,
         state="done", workdir="work/repo-one"):
    d = Path(xdg) / "hw-run" / "jobs" / name
    d.mkdir(parents=True)
    (d / "request.json").write_text(json.dumps({
        "owner": owner, "agent": "glm-pi", "task_id": f"task-{name}",
        "workdir": workdir, "task_mode": "implementation"}), encoding="utf-8")
    (d / "status.json").write_text(json.dumps({
        "state": state, "started_at": started, "owner": owner}), encoding="utf-8")
    if state != "running":
        (d / "result.json").write_text(json.dumps({
            "job_id": name, "status": status, "rc": rc, "reason": reason}),
            encoding="utf-8")
    return d


def _run(xdg, out, night=None, now=NOW):
    argv = [sys.executable, str(MORNING_REPORT), "--out", str(out), "--now", str(now)]
    if night is not None:
        argv += ["--night", str(night)]
    env = os.environ.copy()
    env["XDG_STATE_HOME"] = str(xdg)
    env.pop("HW_BOARD_DB", None)
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=120)


def _pages(out):
    return sorted(p.name for p in Path(out).iterdir() if p.suffix == ".md")


def _read(out, name):
    return (Path(out) / name).read_text(encoding="utf-8")


def test_green_night_page_and_orchestrator_page_no_alert(tmp_path):
    xdg, out = tmp_path / "xdg", tmp_path / "morning"
    _job(xdg, "job-1", "claude:11111111-2222-3333-4444-555555555555", NOW - 3600)
    r = _run(xdg, out, _write_night(tmp_path, night_green()))
    assert r.returncode == 0, r.stderr
    pages = _pages(out)
    assert "night.md" in pages
    assert len(pages) == 2  # ночь + один оркестратор
    text = _read(out, "night.md")
    assert "зелёный" in text
    assert not (Path(out) / "ALERT").exists()  # зелёная ночь: сигнала нет


def test_red_night_with_rollback_is_told_plaintext_no_alert(tmp_path):
    xdg, out = tmp_path / "xdg", tmp_path / "morning"
    _job(xdg, "job-1", "claude:11111111-2222-3333-4444-555555555555", NOW - 7200,
         status="error", rc=1, reason="нет места")
    r = _run(xdg, out, _write_night(tmp_path, night_red_rollback()))
    assert r.returncode == 0, r.stderr
    text = _read(out, "night.md")
    assert "красный" in text
    assert "откат" in text
    assert "почин" in text
    assert not (Path(out) / "ALERT").exists()  # поломка починена откатом: будить не надо


def test_shop_down_is_the_only_case_with_signal(tmp_path):
    xdg, out = tmp_path / "xdg", tmp_path / "morning"
    _job(xdg, "job-1", "claude:11111111-2222-3333-4444-555555555555", NOW - 60)
    r = _run(xdg, out, _write_night(tmp_path, night_shop_down()))
    assert r.returncode == 3, r.stderr  # падение юнита -> OnFailure будит владельца
    alert = Path(out) / "ALERT"
    assert alert.exists()
    assert "Магазин упал" in alert.read_text(encoding="utf-8")
    text = _read(out, "night.md")
    assert "Магазин упал" in text  # сигнал виден и в самой странице


def test_no_orchestrators_means_only_night_page(tmp_path):
    xdg, out = tmp_path / "xdg", tmp_path / "morning"
    # задание старше суток: оркестратора за последние сутки не было
    _job(xdg, "job-old", "claude:11111111-2222-3333-4444-555555555555",
         NOW - (WINDOW_H + 1) * 3600)
    r = _run(xdg, out, _write_night(tmp_path, night_green()))
    assert r.returncode == 0, r.stderr
    assert _pages(out) == ["night.md"]
    assert not (Path(out) / "ALERT").exists()


def test_board_session_gets_its_own_page(tmp_path, monkeypatch):
    xdg, out = tmp_path / "xdg", tmp_path / "morning"
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg))  # доска пишется в фикстуру, не в живую
    monkeypatch.delenv("HW_BOARD_DB", raising=False)
    sys.path.insert(0, str(ROOT / "tools" / "hw-board"))
    import hw_board  # noqa: E402
    db = xdg / "hw-board" / "board.db"
    hw_board.register("claude-session", "claude:99990000-2222-3333-4444-555555555555",
                      repo="demo", branch="topic", owner="coordinator:x")
    with sqlite3.connect(db) as c:
        c.execute("UPDATE entries SET heartbeat=? WHERE id=?",
                  (NOW - 3600, "claude:99990000-2222-3333-4444-555555555555"))
    r = _run(xdg, out, _write_night(tmp_path, night_green()))
    assert r.returncode == 0, r.stderr
    pages = _pages(out)
    assert len(pages) == 2  # ночь + сессия с доски
    orch = _read(out, [p for p in pages if p != "night.md"][0])
    assert "demo" in orch


def test_agy_orchestrator_gets_a_plain_russian_page(tmp_path, monkeypatch):
    """AGY-сессия с доски и её задания — одна страница с русским именем (ADR 0005)."""
    xdg, out = tmp_path / 'xdg', tmp_path / 'out'
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg))
    monkeypatch.delenv("HW_BOARD_DB", raising=False)
    sys.path.insert(0, str(ROOT / "tools" / "hw-board"))
    import hw_board  # noqa: E402
    hw_board.register("agy-session", "agy:conv-1", repo="demo", branch="topic", owner="agy:conv-1")
    with sqlite3.connect(xdg / "hw-board" / "board.db") as c:
        c.execute("UPDATE entries SET heartbeat=? WHERE id=?", (NOW - 3600, "agy:conv-1"))
    _job(xdg, "job-agy", "agy:conv-1", NOW - 60)
    r = _run(xdg, out, _write_night(tmp_path, night_green()))
    assert r.returncode == 0, r.stderr
    pages = [p for p in _pages(out) if p != "night.md"]
    assert pages == ["agy-conv-1.md"]
    text = _read(out, pages[0])
    assert text.splitlines()[0] == "# Оркестратор Антигравити"
    assert "Идентификатор: agy:conv-1." in text and "demo" in text
    assert "Запустил заданий за сутки: 1." in text  # сессия с доски и её задание слиты


def test_pages_are_plain_russian_no_codes_in_first_line(tmp_path):
    xdg, out = tmp_path / "xdg", tmp_path / "morning"
    _job(xdg, "job-1", "claude:11111111-2222-3333-4444-555555555555", NOW - 60)
    _job(xdg, "job-2", "claude:11111111-2222-3333-4444-555555555555", NOW - 30,
         status="error", rc=1, reason="упал тест")
    r = _run(xdg, out, _write_night(tmp_path, night_green()))
    assert r.returncode == 0, r.stderr
    for name in _pages(out):
        first = _read(out, name).splitlines()[0]
        assert first.startswith("# ")
        for bad in ("@", SHA[:8], "job-", "refs/"):
            assert bad not in first
    orch = next(_read(out, n) for n in _pages(out) if n != "night.md")
    assert "Клод" in orch
    assert "2" in orch          # оба задания посчитаны
    assert "упал тест" in orch  # сломанное видно простыми словами


def test_broken_night_file_means_honest_page_and_still_no_alert(tmp_path):
    xdg, out = tmp_path / "xdg", tmp_path / "morning"
    bad = tmp_path / "bad.json"
    bad.write_text("{не json", encoding="utf-8")
    r = _run(xdg, out, night=bad)
    assert r.returncode == 0, r.stderr
    assert _pages(out) == ["night.md"]
    assert "нет" in _read(out, "night.md")
    assert not (Path(out) / "ALERT").exists()


def test_default_out_dir_lives_under_xdg_state_by_date(tmp_path):
    xdg = tmp_path / "xdg"
    night = _write_night(tmp_path, night_green())
    expected_date = datetime.fromtimestamp(NOW).strftime("%Y-%m-%d")
    argv = [sys.executable, str(MORNING_REPORT), "--night", str(night),
            "--now", str(NOW)]
    env = os.environ.copy()
    env["XDG_STATE_HOME"] = str(xdg)
    env.pop("HW_BOARD_DB", None)
    r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    out = xdg / "hw-morning" / expected_date
    assert (out / "night.md").is_file()


def test_owner_named_night_does_not_overwrite_night_page(tmp_path):
    xdg, out = tmp_path / "xdg", tmp_path / "out"
    _job(xdg, "job-night", "night", NOW - 60)
    r = _run(xdg, out, _write_night(tmp_path, night_green()))
    assert r.returncode == 0, r.stderr
    assert _pages(out) == ["night-2.md", "night.md"]
    assert "Идентификатор: night." in _read(out, "night-2.md")
    assert "Идентификатор: night." not in _read(out, "night.md")  # страница ночи цела


def test_non_dict_request_does_not_break_report(tmp_path):
    xdg, out = tmp_path / "xdg", tmp_path / "out"
    d = _job(xdg, "j-bad", "claude:bad", NOW - 60)
    (d / "request.json").write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
    r = _run(xdg, out, _write_night(tmp_path, night_shop_down()))
    assert r.returncode == 3, r.stderr  # сигнал всё равно доходит
    assert (Path(out) / "ALERT").exists()


def test_rerun_without_shop_down_removes_stale_alert(tmp_path):
    xdg, out = tmp_path / "xdg", tmp_path / "out"
    assert _run(xdg, out, _write_night(tmp_path, night_shop_down())).returncode == 3
    assert (Path(out) / "ALERT").exists()
    r = _run(xdg, out, _write_night(tmp_path, night_green(), name="n2.json"))
    assert r.returncode == 0, r.stderr
    assert not (Path(out) / "ALERT").exists()
