"""install/tests/test_noise_rewrite.py — тесты хука PreToolUse:Bash.

Каждое правило имеет пару: положительный и отрицательный тесты.
Проверяются идемпотентность, байпасы и fail-safe."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "hooks" / "noise_rewrite.py"


def run_hook(payload: dict | str) -> dict:
    raw = json.dumps(payload) if isinstance(payload, dict) else payload
    res = subprocess.run(
        [sys.executable, str(HOOK)],
        input=raw,
        text=True,
        capture_output=True,
        check=True
    )
    assert res.returncode == 0
    out = res.stdout.strip()
    return json.loads(out) if out else {}


def test_pytest_noise_positive():
    p = {"tool_name": "Bash", "tool_input": {"command": "pytest tests/test_foo.py"}}
    rep = run_hook(p)
    cmd = rep["hookSpecificOutput"]["updatedInput"]["command"]
    assert "-q" in cmd
    assert "--tb=short" in cmd
    assert "-rf" in cmd
    assert "команда переписана: было" in rep["hookSpecificOutput"]["additionalContext"]
    assert not any(f in cmd.split() for f in ("-x", "--maxfail", "-k", "-m", "--deselect"))  # P1-3: набор тестов не сужается


def test_pytest_noise_negative():
    p = {"tool_name": "Bash", "tool_input": {"command": "pytest -q --tb=short -rf tests/test_foo.py"}}
    rep = run_hook(p)
    assert rep == {} or "updatedInput" not in rep.get("hookSpecificOutput", {})


def _rewritten(command: str):
    rep = run_hook({"tool_name": "Bash", "tool_input": {"command": command}})
    return rep.get("hookSpecificOutput", {}).get("updatedInput", {}).get("command")


def test_pytest_rewritten_only_when_it_is_the_command():
    """Граница команды: pytest-исполняемая команда переписывается в любом сегменте."""
    cases = {
        "cd x && pytest tests/a.py": "cd x && pytest -q --tb=short -rf tests/a.py",
        "FOO=1 BAR=2 pytest tests/a.py": "FOO=1 BAR=2 pytest -q --tb=short -rf tests/a.py",
        "python3 -m pytest tests/a.py": "python3 -m pytest -q --tb=short -rf tests/a.py",
        "python -m pytest tests/a.py": "python -m pytest -q --tb=short -rf tests/a.py",
        "/opt/v/bin/pytest tests/a.py": "/opt/v/bin/pytest -q --tb=short -rf tests/a.py",
        "echo hi; pytest -q tests/a.py": "echo hi; pytest --tb=short -rf -q tests/a.py",
    }
    for cmd, want in cases.items():
        assert _rewritten(cmd) == want, cmd


def test_pytest_as_argument_is_untouched():
    """pytest лишь аргумент: grep -v pytest, текст echo, имя файла - не трогаем (BL-b644994c)."""
    for cmd in (
        "cat a.txt | grep -v pytest",
        "grep -rn pytest install/",
        "echo run pytest tests/x.py",
        "echo 'a && pytest b'",
        "ls pytest.ini",
        "pip install pytest",
    ):
        assert _rewritten(cmd) is None, cmd


def test_pytest_collect_only_is_untouched():
    for cmd in ("pytest --collect-only tests/", "python3 -m pytest tests/ --collect-only", "pytest --co tests/"):
        assert _rewritten(cmd) is None, cmd


def test_pytest_in_second_segment_does_not_leak_into_first():
    cmd = "grep pytest a.txt && pytest tests/a.py"
    assert _rewritten(cmd) == "grep pytest a.txt && pytest -q --tb=short -rf tests/a.py"


def test_tail_noise_positive():
    p = {"tool_name": "Bash", "tool_input": {"command": "tail /var/log/system.log"}}
    rep = run_hook(p)
    cmd = rep["hookSpecificOutput"]["updatedInput"]["command"]
    assert cmd == "tail -n 100 /var/log/system.log"
    assert "команда переписана: было" in rep["hookSpecificOutput"]["additionalContext"]
    assert "стало" in rep["hookSpecificOutput"]["additionalContext"]


def test_tail_noise_negative():
    p = {"tool_name": "Bash", "tool_input": {"command": "tail -n 25 /var/log/system.log"}}
    rep = run_hook(p)
    assert rep == {} or "updatedInput" not in rep.get("hookSpecificOutput", {})


def test_journalctl_noise_positive():
    p = {"tool_name": "Bash", "tool_input": {"command": "journalctl -u nginx"}}
    rep = run_hook(p)
    cmd = rep["hookSpecificOutput"]["updatedInput"]["command"]
    assert cmd == "journalctl -u nginx -n 100"
    assert "команда переписана: было" in rep["hookSpecificOutput"]["additionalContext"]
    assert "стало" in rep["hookSpecificOutput"]["additionalContext"]


def test_journalctl_noise_negative():
    p = {"tool_name": "Bash", "tool_input": {"command": "journalctl -n 50 -u nginx"}}
    rep = run_hook(p)
    assert rep == {} or "updatedInput" not in rep.get("hookSpecificOutput", {})


def test_log_show_noise_positive():
    p = {"tool_name": "Bash", "tool_input": {"command": "log show"}}
    rep = run_hook(p)
    cmd = rep["hookSpecificOutput"]["updatedInput"]["command"]
    assert cmd == "log show --last 5m"
    assert "команда переписана: было" in rep["hookSpecificOutput"]["additionalContext"]
    assert "стало" in rep["hookSpecificOutput"]["additionalContext"]


def test_log_show_noise_negative():
    p = {"tool_name": "Bash", "tool_input": {"command": "log show --last 1m"}}
    rep = run_hook(p)
    assert rep == {} or "updatedInput" not in rep.get("hookSpecificOutput", {})


def test_cat_log_noise_positive():
    p = {"tool_name": "Bash", "tool_input": {"command": "cat /tmp/run.log"}}
    rep = run_hook(p)
    cmd = rep["hookSpecificOutput"]["updatedInput"]["command"]
    assert cmd == "tail -n 100 /tmp/run.log"
    assert "команда переписана: было" in rep["hookSpecificOutput"]["additionalContext"]
    assert "стало" in rep["hookSpecificOutput"]["additionalContext"]


def test_cat_log_noise_negative():
    p = {"tool_name": "Bash", "tool_input": {"command": "cat /tmp/run.py"}}
    rep = run_hook(p)
    assert rep == {} or "updatedInput" not in rep.get("hookSpecificOutput", {})


def test_git_log_unbounded_positive():
    p = {"tool_name": "Bash", "tool_input": {"command": "git log --oneline"}}
    rep = run_hook(p)
    cmd = rep["hookSpecificOutput"]["updatedInput"]["command"]
    assert cmd == "git log -n 20 --oneline"
    assert "команда переписана: было" in rep["hookSpecificOutput"]["additionalContext"]
    assert "стало" in rep["hookSpecificOutput"]["additionalContext"]


def test_git_log_unbounded_negative():
    p = {"tool_name": "Bash", "tool_input": {"command": "git log -n 5 --oneline"}}
    rep = run_hook(p)
    assert rep == {} or "updatedInput" not in rep.get("hookSpecificOutput", {})


def test_git_diff_unbounded_positive():
    p = {"tool_name": "Bash", "tool_input": {"command": "git diff"}}
    rep = run_hook(p)
    cmd = rep["hookSpecificOutput"]["updatedInput"]["command"]
    assert cmd == "git diff --stat"
    assert "команда переписана: было" in rep["hookSpecificOutput"]["additionalContext"]
    assert "стало" in rep["hookSpecificOutput"]["additionalContext"]


def test_git_diff_unbounded_negative():
    p = {"tool_name": "Bash", "tool_input": {"command": "git diff install/instructions.py"}}
    rep = run_hook(p)
    assert rep == {} or "updatedInput" not in rep.get("hookSpecificOutput", {})


def test_raw_bypass_positive():
    p = {"tool_name": "Bash", "tool_input": {"command": "HOLLYWOOL_NOISE_RAW=1 pytest tests/"}}
    rep = run_hook(p)
    assert rep == {} or "updatedInput" not in rep.get("hookSpecificOutput", {})


def test_ci_command_bypass_positive():
    p = {"tool_name": "Bash", "tool_input": {"command": "python3 .github/checks/run_tests.py"}}
    rep = run_hook(p)
    assert rep == {} or "updatedInput" not in rep.get("hookSpecificOutput", {})


def test_ci_markers_gate_check_and_gates_md_bypass():
    for cmd in ("node scripts/gate-check.mjs && pytest tests/", "cat .agent/artifacts/GATES.md && pytest tests/"):
        rep = run_hook({"tool_name": "Bash", "tool_input": {"command": cmd}})
        assert rep == {} or "updatedInput" not in rep.get("hookSpecificOutput", {}), cmd


def test_multiline_command_untouched():
    """P0-3: heredoc со словом pytest внутри и продолжение строки не переписываются."""
    for cmd in ("python3 - <<'EOF'\nprint('run pytest later')\nEOF", "cd /tmp && \\\n  pytest tests/"):
        rep = run_hook({"tool_name": "Bash", "tool_input": {"command": cmd}})
        assert rep == {} or "updatedInput" not in rep.get("hookSpecificOutput", {}), cmd


def test_announcement_redacts_secret_in_command():
    """P0-4: объявление «было … стало …» не возвращает секрет из командной строки."""
    token = "sk-" + "ant-api03-" + "SUPERSECRETVALUE0000" + "x" * 8  # собирается в рантайме: гейт no_secrets.py
    cmd = 'curl -H "Authorization: ' + "Bear" + "er " + token + '" https://api.example.com'  # P0-A: без литерала bearer
    rep = run_hook({"tool_name": "Bash", "tool_input": {"command": cmd}})
    ann = rep["hookSpecificOutput"]["additionalContext"]
    assert "команда переписана: было" in ann and token not in ann


def test_malformed_input_negative():
    res = subprocess.run(
        [sys.executable, str(HOOK)],
        input="{bad json...",
        text=True,
        capture_output=True
    )
    assert res.returncode == 0
    assert json.loads(res.stdout.strip()) == {}


def test_ambiguous_pytest_text_is_left_byte_for_byte():
    """Codex 10.11: имя файла со словом pytest и текст в подстановках/ANSI-C не трогаем."""
    for cmd in (
        "'/tmp/my/pytest helper' --version",
        '"/tmp/my/pytest helper" --version',
        'echo "$(printf "%s" "x; pytest y")"',
        "echo $'it\\'s; pytest x'",
        "echo `pytest x`",
        "pytest 'unterminated",
        "pytest tests/ # pytest tail",
        "(pytest tests/)",
    ):
        assert _rewritten(cmd) in (None, cmd), cmd


def test_pytest_with_quoted_assignment_value_is_rewritten():
    assert _rewritten("VAR='a b' pytest tests/") == "VAR='a b' pytest -q --tb=short -rf tests/"
    assert _rewritten("cd 'a b' && pytest tests/") == "cd 'a b' && pytest -q --tb=short -rf tests/"
