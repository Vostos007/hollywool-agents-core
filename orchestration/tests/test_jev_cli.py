"""CLI сита: --json валиден и содержит cost_usd, строка jev: на месте, rc=0."""
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
DIFF = """diff --git a/demo.py b/demo.py
--- a/demo.py
+++ b/demo.py
@@ -1,2 +1,3 @@
 import os
+print(os.environ)
 x = 1
"""


def _run(argv, stdin_text=None):
    env = {k: v for k, v in os.environ.items()
           if k not in ("OPENROUTER_API_KEY", "JEV_BACKEND")}
    return subprocess.run([sys.executable, "-m", "orchestration.jev.cli", *argv],
                          input=stdin_text, capture_output=True, text=True,
                          cwd=str(REPO), env=env, timeout=60)


def test_cli_json_report_is_valid_and_has_cost(tmp_path):
    diff_file = tmp_path / "demo.diff"
    diff_file.write_text(DIFF, encoding="utf-8")
    r = _run(["--diff", str(diff_file), "--json", "--backend", "mock"])
    assert r.returncode == 0, r.stderr
    report = json.loads(r.stdout)
    assert report["degraded"] is False
    assert report["suspicious"] == 1 and report["clean"] == 0
    assert "cost_usd" in report and report["cost_usd"] == 0.0
    assert "tokens" in report and report["hunks"][0]["file"] == "demo.py"


def test_cli_stdin_and_table_line(tmp_path):
    r = _run(["--diff", "-", "--backend", "mock"], stdin_text=DIFF)
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines()[0] == "file\tlines\taxes\tmax"
    assert any(line.startswith("demo.py\t") for line in r.stdout.splitlines())
    assert "jev: 0 ханков чисто, 1 подозрительных, $0.000000, degraded=False" in r.stdout


def test_cli_no_key_without_mock_is_degraded_but_rc_zero(tmp_path):
    diff_file = tmp_path / "demo.diff"
    diff_file.write_text(DIFF, encoding="utf-8")
    r = _run(["--diff", str(diff_file)])  # real-бэкенд без ключа
    assert r.returncode == 0, r.stderr
    assert "degraded=True" in r.stdout
    assert "Traceback" not in r.stderr


# Наряд jev-shared-key п.1: флаг --keyed у сита — тот же один вход, что у relay.

def test_cli_keyed_without_key_runs_reexec_once(monkeypatch, capsys):
    """(+) --keyed без ключа: один reexec argv без --keyed, stdout дочернего
    (JSON отчёта) напечатан, rc 0, локальный прогон не стартовал."""
    import types

    from orchestration.jev import cli

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    calls = []
    report = json.dumps({"clean": 1, "suspicious": 0, "cost_usd": 0.0,
                         "tokens": 1, "hunks": [], "degraded": False})
    monkeypatch.setattr(cli.keyed, "reexec_with_key",
                        lambda argv, *, timeout: calls.append(
                            {"argv": list(argv), "timeout": timeout})
                        or types.SimpleNamespace(returncode=0, stdout=report + "\n", stderr=""))
    rc = cli.main(["--diff", "-", "--json", "--keyed"])
    assert rc == 0 and len(calls) == 1
    assert calls[0]["argv"] == ["-m", "orchestration.jev.cli", "--diff", "-", "--json"]
    assert calls[0]["timeout"] == cli.REEXEC_TIMEOUT_S
    assert json.loads(capsys.readouterr().out)["clean"] == 1


def test_cli_keyed_wrapper_failure_degrades_with_reason(monkeypatch, capsys):
    """(-) обёртка rc 2 / пустой stdout: причина в stderr, обычный путь без
    ключа — degraded=True, rc 0, второго reexec нет."""
    import types

    from orchestration.jev import cli

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    import io

    for rc, stdout, why in ((2, "", "обёртка ключа: rc 2"), (0, "", "ответ обёртки не JSON")):
        monkeypatch.setattr("sys.stdin", io.StringIO(DIFF))
        calls = []
        monkeypatch.setattr(cli.keyed, "reexec_with_key", lambda argv, *, timeout: (
            calls.append(1) or types.SimpleNamespace(
                returncode=rc, stdout=stdout, stderr="")))
        rc_code = cli.main(["--diff", "-", "--json", "--keyed"])
        captured = capsys.readouterr()
        assert rc_code == 0 and len(calls) == 1, why
        assert f"jev: {why}, работаю без ключа" in captured.err, why
        assert json.loads(captured.out)["degraded"] is True, why


def test_cli_without_keyed_never_reexeces(monkeypatch, tmp_path):
    """(-) без флага --keyed: reexec не поднимается, сито работает как раньше."""
    import io

    from orchestration.jev import cli

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(DIFF))
    calls = []
    monkeypatch.setattr(cli.keyed, "reexec_with_key",
                        lambda argv, *, timeout: calls.append(list(argv)))
    rc = cli.main(["--diff", "-", "--backend", "mock"])
    assert rc == 0 and calls == []
