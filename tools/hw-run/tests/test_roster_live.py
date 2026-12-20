"""Exact catalog membership, including provider and effort-qualified native ids."""
import signal
import subprocess
import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_roster_live as live
import hw_run


def test_pi_membership_is_provider_qualified():
    output = "provider model context\np-one model-a 1M\np-two model-ab 1M\n"
    assert live.catalog_ids("pi", output) == {"p-one/model-a", "p-two/model-ab"}


def test_other_catalogs_are_exact_not_substring_matches():
    assert live.catalog_ids("opencode2", "p/model-fast\np/model-ultrafast\n") == {"p/model-fast", "p/model-ultrafast"}
    assert live.catalog_ids("cursor-agent", "Available models\nauto - Auto (default)\n") == {"auto"}
    assert live.catalog_ids("agy", "Fetching available models...\nm-high\tModel (High)\n") == {"m-high"}


def test_check_reports_missing_effort_variant_without_launching_tasks():
    entry = {"id": "x", "hw_run": {"cli": "agy", "provider": "p", "default_model": "m", "models": {
        "m": {"efforts": {"low": "m-low", "high": "m-high"}, "default_effort": "high"}}}}
    row = live.check_entry(entry, {"agy": {"m-high"}})
    assert row["model"] == "m-high"
    assert row["missing"] == ["m-low"]
    assert live.check_entry(entry, {"agy": {"m-high", "m-low"}})["missing"] == []


def test_default_level_comes_from_the_shared_hw_run_rule():
    """#664: проверка каталога выбирает уровень той же функцией, что запуск.
    default_effort: max у модели без high не берётся — наибольший ниже max.
    Единственный max без явного запроса не берётся: в строке остаётся id модели."""
    entry = {"id": "x", "hw_run": {"cli": "agy", "provider": "p", "default_model": "m", "models": {
        "m": {"efforts": {"low": "m-low", "max": "m-max"}, "default_effort": "max"}}}}
    assert live.check_entry(entry, {"agy": {"m-low", "m-max"}})["model"] == "m-low"
    sole = {"id": "x", "hw_run": {"cli": "agy", "provider": "p", "default_model": "m", "models": {
        "m": {"efforts": {"max": "m-max"}}}}}
    assert live.check_entry(sole, {"agy": {"m-max"}})["model"] == "m"


def test_real_agy_check_entry_matches_launch_model_without_effort(monkeypatch):
    root = Path(__file__).resolve().parents[3]
    monkeypatch.setenv("HW_RUN_ROSTER", str(root / "roster.yaml"))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(root / "models.yaml"))
    agy = next(e for e in yaml.safe_load((root / "roster.yaml").read_text())["models"] if e["id"] == "agy")
    catalog = {"agy": {f"gemini-4-neon-{level}" for level in ("low", "medium", "high", "xhigh")}}
    row = live.check_entry(agy, catalog)
    plan = hw_run.resolve_plan("agy")
    assert plan["resolved_model_id"] == "gemini-4-neon-low"
    assert row["model"] == plan["resolved_model_id"]


def test_main_lists_only_catalog_commands(monkeypatch):
    calls = []

    class Proc:
        pid = 0  # kills are not expected on this path; start_ticks(0) is None

        def wait(self, timeout=None):
            return 0

    def popen(argv, **kwargs):
        calls.append(argv)
        # Cursor can exit before flushing PIPE output. Capture into a regular fd instead.
        assert kwargs["stdin"] is live.subprocess.DEVNULL and kwargs["start_new_session"] is True
        assert kwargs["stdout"].fileno() >= 0
        kwargs["stdout"].write("auto - Auto (default)\n".encode())
        return Proc()

    monkeypatch.setattr(live.subprocess, "Popen", popen)
    monkeypatch.setattr(live, "roster_entries", lambda: [])
    assert live.main() == 0
    assert calls == [["pi", "--list-models"], ["opencode2", "models"], ["cursor-agent", "models"], ["agy", "models"]]


def test_runner_termination_flag_stops_the_catalog_wait_and_kills_the_group(tmp_path, monkeypatch):
    """Заметка 3 (PR-4a, круг 2): SIGTERM раннеру hw-run (флаг _CLI_TERMINATED, ожидание
    каталога шло бы до таймаута) — флаг замечен в цикле ожидания, группа запуска убита,
    шаг вернулся с меткой terminated, не дожидаясь таймаута."""
    monkeypatch.setattr(live.hw_run, "_CLI_TERMINATED", True)
    argv = [sys.executable, "-c", "import time; time.sleep(30)"]
    started = time.monotonic()
    output, failure = live.run_catalog(argv, timeout_s=30)
    assert (output, failure) == ("", "terminated")
    assert time.monotonic() - started < 10  # не ждали 30 секунд таймаута


def test_sigterm_to_the_waiting_process_kills_the_cli_group(tmp_path):
    """Заметка 3 (PR-4a, круг 2): SIGTERM самому процессу во время ожидания каталога —
    обработчик ставит флаг, ожидание замечает его срезом, убивает группу CLI и возвращает
    terminated; потомок, порождённый CLI (своя сессия), не остаётся жить."""
    tools = Path(live.__file__).resolve().parent
    marker = tmp_path / "grandchild.pid"
    child = ("import os, time\n"
             f"open({str(marker)!r}, 'w').write(str(os.getpid()))\n"
             "time.sleep(30)\n")
    helper = tmp_path / "helper.py"
    helper.write_text(
        "import signal, sys\n"
        f"sys.path.insert(0, {str(tools)!r})\n"
        "import check_roster_live as live\n"
        "signal.signal(signal.SIGTERM, live._flag_terminated)\n"
        "print(live.run_catalog([sys.executable, '-c', " + repr(child) +
        "], timeout_s=30), flush=True)\n",
        encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(helper)], stdout=subprocess.PIPE)
    deadline = time.monotonic() + 10
    while not marker.exists() and time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.05)
    assert marker.exists(), "CLI-потомок не запустился"
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=10)  # вернулся быстро, не через 30 секунд
    assert b"'terminated'" in out, out
    pid = int(marker.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
        except OSError:
            break  # процесса больше нет
        # живой спящий потомок (S) — утечка; мёртвый (Z, пока его не забрал init) — не утечка
        assert state == "Z", f"потомок CLI {pid} жив: состояние {state}"
        time.sleep(0.1)


def test_catalog_timeout_kills_children_spawned_by_the_cli(tmp_path):
    """Возврат ревью 2 (PR-4): таймаут опроса каталога убивает всю группу запуска — дочерний
    процесс, порождённый опрашиваемым CLI, не остаётся жить после возврата шага."""
    marker = tmp_path / "grandchild.pid"
    argv = [sys.executable, "-c",
            "import os, time\n"
            "p = os.fork()\n"
            "if p == 0:\n"
            f"    open({str(marker)!r}, 'w').write(str(os.getpid()))\n"
            "    time.sleep(30)\n"
            "time.sleep(30)\n"]
    output, failure = live.run_catalog(argv, timeout_s=0.5)
    assert (output, failure) == ("", "timeout")
    pid = int(marker.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
        except OSError:
            break  # процесса больше нет
        # живой спящий потомок (S) — утечка; мёртвый (Z, пока его не забрал init) — не утечка
        assert state == "Z", f"потомок CLI {pid} жив: состояние {state}"
        time.sleep(0.1)
