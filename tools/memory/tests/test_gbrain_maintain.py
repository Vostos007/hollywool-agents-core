"""gbrain_maintain: внешнее поведение CLI на подставной команде.

Скрипт зовётся так, как его зовёт реестр дел: subprocess.
Настоящие gbrain/docker/sudo не вызываются — подставной скрипт печатает
заготовленный JSON и выходит с заготовленным кодом; состояние скрипта живёт
во временно XDG_STATE_HOME. Все имена вымышленные.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "tools" / "memory" / "gbrain_maintain.py"
SUBPROC_TIMEOUT = 60  # сек: внешний cap, чтобы тест не висел

FAKE = """\
import json, os, sys, time
spec = json.load(open(os.environ["FAKE_SPEC"]))
if spec.get("sleep"):
    time.sleep(spec["sleep"])
sys.stdout.write(spec["stdout"])
sys.stdout.flush()
sys.exit(spec.get("rc", 0))
"""

REPORT_KEYS = {"mode", "page_count", "stale_pages", "missing_embeddings", "actions", "time"}


def sample(mode="safe", pc_before=100, pc_after=100, stale=(13, 9), missing=50, actions=None):
    """Ответ gbrain maintain --json той же формы, что живой (кратко)."""
    if actions is None:
        actions = [
            {"name": "extract_stale", "status": "applied", "message": "Обработано 9 страниц."},
            {"name": "cycle_freshness", "status": "ok", "message": "Источники свежие."},
        ]

    def health(pc, stale_n):
        return {"page_count": pc, "stale_pages": stale_n, "missing_embeddings": missing}

    return {
        "mode": mode,
        "before": {"health": health(pc_before, stale[0])},
        "after": {"health": health(pc_after, stale[1])},
        "actions": actions,
    }


@pytest.fixture
def fake(tmp_path):
    """Подставной исполнитель: печатает spec["stdout"] и выходит с кодом spec["rc"].

    Возвращает run(spec, timeout_s): запуск gbrain_maintain.py с --cmd на фейк
    и XDG_STATE_HOME во временной папке; замеряет время и возвращает путь состояния.
    """
    script = tmp_path / "fake_gbrain.py"
    script.write_text(FAKE, encoding="utf-8")
    spec_path = tmp_path / "spec.json"
    state = tmp_path / "state"

    def run(spec, timeout_s=15):
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        env = dict(os.environ, FAKE_SPEC=str(spec_path), XDG_STATE_HOME=str(state))
        cmd = [sys.executable, str(SCRIPT),
               "--cmd", f"{sys.executable} {script}",
               "--timeout-s", str(timeout_s)]
        started = time.monotonic()
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=SUBPROC_TIMEOUT, env=env)
        return {"proc": proc, "elapsed": time.monotonic() - started, "state": state}

    return run


def report_path(state: Path) -> Path:
    return state / "hw-run" / "gbrain-maintain" / "last.json"


def test_success_writes_last_and_rotates_prev(fake):
    first = fake({"stdout": json.dumps(sample(stale=(13, 9), missing=50)), "rc": 0})
    assert first["proc"].returncode == 0
    out_lines = first["proc"].stdout.strip().splitlines()
    assert len(out_lines) == 1 and out_lines[0]  # одна строка итога
    report = json.loads(report_path(first["state"]).read_text(encoding="utf-8"))
    assert set(report) == REPORT_KEYS  # краткий отчёт, без doctor и прочего
    assert report["mode"] == "safe"
    assert report["page_count"] == {"before": 100, "after": 100}
    assert report["stale_pages"] == {"before": 13, "after": 9}
    assert report["missing_embeddings"] == 50
    assert [a["name"] for a in report["actions"]] == ["extract_stale", "cycle_freshness"]
    assert report["actions"][0]["status"] == "applied"
    assert report["actions"][0]["message"]
    prev = first["state"] / "hw-run" / "gbrain-maintain" / "prev.json"
    assert not prev.exists()  # первый запуск: прошлоого отчёта нет

    second = fake({"stdout": json.dumps(sample(pc_after=101, stale=(9, 5))), "rc": 0})
    assert second["proc"].returncode == 0
    assert json.loads(prev.read_text(encoding="utf-8")) == report  # прежний last стал prev
    new_report = json.loads(report_path(second["state"]).read_text(encoding="utf-8"))
    assert new_report["page_count"] == {"before": 100, "after": 101}
    assert new_report["stale_pages"] == {"before": 9, "after": 5}


def test_page_count_drop_fails(fake):
    r = fake({"stdout": json.dumps(sample(pc_after=99)), "rc": 0})
    assert r["proc"].returncode != 0
    err_lines = r["proc"].stderr.strip().splitlines()
    assert len(err_lines) == 1 and err_lines[0]
    assert not report_path(r["state"]).exists()


def test_child_nonzero_fails(fake):
    r = fake({"stdout": json.dumps(sample()), "rc": 3})
    assert r["proc"].returncode != 0
    assert "3" in r["proc"].stderr
    assert not report_path(r["state"]).exists()


def test_not_json_fails(fake):
    r = fake({"stdout": "привет, это не JSON\n", "rc": 0})
    assert r["proc"].returncode != 0
    assert r["proc"].stderr.strip()
    assert not report_path(r["state"]).exists()


@pytest.mark.parametrize("status", ["failed", "error"])
def test_bad_action_status_fails(fake, status):
    actions = [{"name": "extract_stale", "status": status, "message": "boom"}]
    r = fake({"stdout": json.dumps(sample(actions=actions)), "rc": 0})
    assert r["proc"].returncode != 0
    assert status in r["proc"].stderr
    assert not report_path(r["state"]).exists()


def test_timeout_fails_fast(fake):
    r = fake({"stdout": "", "sleep": 30, "rc": 0}, timeout_s=1)
    assert r["proc"].returncode != 0
    assert "таймаут" in r["proc"].stderr
    assert r["elapsed"] < 25
    assert not report_path(r["state"]).exists()


def test_timeout_message_tells_what_was_killed(fake):
    """по таймауту убит только локальный вызов (sudo -n docker exec); процесс
    в контейнере мог продолжиться — сообщение не заявляет убийство контейнерного процесса."""
    r = fake({"stdout": "", "sleep": 30, "rc": 0}, timeout_s=1)
    assert r["proc"].returncode != 0
    err = r["proc"].stderr
    assert "таймаут" in err and "локальн" in err and "контейнере" in err and "продолжиться" in err
    assert "процесс убит" not in err


@pytest.mark.parametrize("mode", ["full", None, ""])
def test_non_safe_mode_fails(fake, mode):
    """Долг #639: запуск всегда --safe; ответ с иным режимом не принимается."""
    r = fake({"stdout": json.dumps(sample(mode=mode)), "rc": 0})
    assert r["proc"].returncode != 0
    assert "safe" in r["proc"].stderr
    assert not report_path(r["state"]).exists()
