"""Тесты дневного запретного хука hooks/block_heavy_tests_daytime.py."""
from __future__ import annotations

import io
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hooks"))

import block_heavy_tests_daytime as bh

PARIS = ZoneInfo("Europe/Paris")
DAY = datetime(2026, 12, 9, 14, 0, tzinfo=PARIS)
NIGHT = datetime(2026, 12, 9, 2, 0, tzinfo=PARIS)


@pytest.mark.parametrize("dt,expected", [
    (datetime(2026, 12, 9, 6, 59, tzinfo=PARIS), False),
    (datetime(2026, 12, 9, 7, 0, tzinfo=PARIS), True),
    (datetime(2026, 12, 9, 22, 59, tzinfo=PARIS), True),
    (datetime(2026, 12, 9, 23, 0, tzinfo=PARIS), False),
    # Летнее время (DST, CEST)
    (datetime(2026, 7, 15, 7, 0, tzinfo=PARIS), True),
    (datetime(2026, 7, 15, 23, 0, tzinfo=PARIS), False),
])
def test_daytime_window_boundaries(dt, expected):
    assert bh.is_daytime(dt) is expected


@pytest.mark.parametrize("cmd", [
    "pytest",
    "pytest -q",
    "pytest .",
    "pytest tests/",
    "python3 -m pytest",
    "python3 -m pytest tools/hw-run/tests",
    "pytest -k ''",
    "pytest -k '*'",
    "pytest -k test",
    "cd /tmp && pytest -q",
    "timeout 60 python3 -m pytest -q",
    "HW_ALLOW_FULL_TESTS=1 pytest -q",  # агент не может сам себя разблокировать из строки!
    "python3 .github/checks/run_tests.py",
    "python3 .github/checks/run_tests.py --mode fast",
    "python3 .github/checks/run_nightly_tests.py --shard 1/2",
    "echo ok\npytest -q",
    'echo "a\nb"; pytest -q',
    "echo ok # inline comment\npytest -q",
    r"echo ok\ ; pytest -q",
    "unittest discover",
    "npm test",
    "npm run test",
    "bun test",
    "python3 -m unittest discover -s tests",
    # Простые перенаправления убраны — их цель не делает полный прогон целевым.
    "pytest -q 2>&1 | tail -15",
    "pytest -q > log.txt 2>&1",
    "pytest -q &> out.txt",
    "pytest tests/ 2>/dev/null",
    "pytest&>/dev/null",
    "pytest -q > suite.py",
    "pytest -q < suite.py",
    "pytest --maxfail 0 2>/dev/null tests/ tests/test_a.py",
    "pytest -q >>log.py 2>&1; echo rc=$?",
    "pytest >suite.py",  # на main цель принималась за тестовый файл
])
def test_blocks_bare_full_suites_during_daytime(cmd):
    reason = bh.check_command(cmd, now=DAY, env_allow=False)
    assert reason is not None and "BLOCKED" in reason


@pytest.mark.parametrize("cmd", [
    "pytest tests/test_chat_headsup_hook.py",
    "pytest tests/test_chat_headsup_hook.py::test_x -v",
    "python3 -m pytest tests/test_a.py tests/test_b.py -q",
    "pytest -k test_specific_case",
    "pytest --collect-only",
    "pytest --version",
    "python3 .github/checks/run_fast_tests.py",
    "npm test -- tests/foo.test.ts",
    "bun test tests/chat.test.ts",
    "python3 -m unittest tests/test_startup_budget.py",
    "echo 'do not run pytest blindly'",
    'echo "\n" pytest -q',
    "grep -rn pytest tools/",
    "git commit -m 'fix pytest'",
    # Целевые запуски с простыми перенаправлениями (ложные отказы до этого шага).
    "python3 -m pytest -q tests/test_a.py 2>&1 | tail -15",
    "pytest tests/test_a.py > log.txt; echo rc=$?",
    "timeout 300 python3 -m pytest -q -p no:cacheprovider tests/test_a.py::TestX 2>&1 | tail -3",
    "pytest tests/test_a.py &>out.txt",
    "pytest tests/test_a.py >>log 2>/dev/null",
    "pytest tests/test_a.py 2>&1|tail -3",
    "pytest tests/test_a.py <input.txt",
    "false &&>log pytest tests/test_a.py",
    "pytest tests/test_a.py &>>log",
    "# Don't run the full suite\npytest tests/test_a.py > /dev/null # it's targeted",
])
def test_allows_targeted_tests_and_non_test_commands_during_daytime(cmd):
    assert bh.check_command(cmd, now=DAY, env_allow=False) is None


def test_allows_full_suite_at_night_or_with_trusted_env():
    assert bh.check_command("pytest -q", now=NIGHT, env_allow=False) is None
    assert bh.check_command("python3 .github/checks/run_tests.py", now=NIGHT, env_allow=False) is None
    assert bh.check_command("pytest -q", now=DAY, env_allow=True) is None


def test_main_handles_claude_codex_and_agy_payloads(monkeypatch, capsys):
    monkeypatch.setattr(bh, "is_daytime", lambda now=None: True)
    monkeypatch.delenv("HW_ALLOW_FULL_TESTS", raising=False)

    # Claude Bash payload -> exit 2 + stderr (or JSON deny)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": "pytest -q"}})))
    rc = bh.main()
    captured = capsys.readouterr()
    assert rc == 2 or "deny" in captured.out.lower()
    assert "BLOCKED" in (captured.err + captured.out)

    # Codex exec_command payload -> blocked
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_name": "exec_command", "tool_input": {"cmd": "python3 -m pytest"}})))
    rc = bh.main()
    captured = capsys.readouterr()
    assert rc == 2 or "deny" in captured.out.lower()

    # AGY run_command payload with targeted test -> allowed (rc=0, empty)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"toolName": "run_command", "args": {"CommandLine": "pytest tests/test_one.py"}})))
    assert bh.main() == 0
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


@pytest.mark.parametrize("cmd", [
    # Не простой вид: шаг ничего не меняет, решение — прежнее.
    "pytest out>a.py",
    "pytest {fd}>x.py",
    "pytest 10>x.py",
    "pytest >'suite.py'",
    "pytest >&'suite.py'",
    "pytest >|/dev/null tests/",
    "pytest <<< suite.py",
    "pytest <<EOF\nx\nEOF",
    "pytest > >(cat - tests/test_a.py -n)",
    "pytest $(</dev/null)tests/test_a.py",
    "pytest tests.py\\ 2>/dev/null",
    "pytest tests/test_a.py 2>\\\n&1 tests/",
    "echo `pytest`>x",
    "name=x; pytest tests/${name%>}.py",
    "pytest 'a>b'tests/",
    "pytest \"tests/\">x",
    "pytest >",
    "pytest 2>&x",
    "pytest >log\rtest_a.py",
    "[[ a > b ]] && pytest tests/test_a.py",
    "(( 2 > 1 )) && pytest tests/test_a.py",
    "echo ok # '\necho ok >| /dev/null # '\npytest tests/test_a.py > /dev/null",
    "printf %s \r#'line 1\n > out \r#'",
    "shopt -s nullglob; pytest tests/test_missing_*.py > /dev/null",
    "pytest tests/test_?.py > /dev/null",
    "n=$[ 2 > 1 ]; pytest tests/test_a.py > /dev/null",
    'pytest tests/test_a.py 2>&1 | (tail -3)# > "quoted"',
    "pytest tests/test_a.py > /dev/null; ! true",
    "pytest tests/test_a.py > out{1,2}",
    "true &&&>&1 pytest",
    "pytest tests/test_a.py >>&1",
])
def test_non_simple_redirections_leave_the_command_unchanged(cmd):
    assert bh._strip_simple_redirections(cmd) == cmd


def test_a_refusal_for_a_heredoc_command_suggests_writing_the_text_to_a_file():
    reason = bh.check_command("git commit -F - <<'EOF'\nfix\n\npytest tests/\nEOF", now=DAY, env_allow=False)
    assert reason is not None and "BLOCKED" in reason and "git commit -F файл" in reason
    plain = bh.check_command("pytest tests/", now=DAY, env_allow=False)
    assert plain is not None and "heredoc" not in plain


# --- дневной предел целевых файлов/узлов pytest (issue #866, п.1) -----------------


def _targets(n: int, node: str = "") -> str:
    return " ".join(f"tests/test_{i}.py{node}" for i in range(1, n + 1))


def test_day_target_limit_allows_eight_files():
    assert bh.check_command(f"pytest {_targets(8)}", now=DAY, env_allow=False) is None


def test_day_target_limit_blocks_nine_files():
    reason = bh.check_command(f"pytest {_targets(9)}", now=DAY, env_allow=False)
    assert reason is not None and "BLOCKED" in reason
    assert "9" in reason and "8" in reason and "ноч" in reason


def test_night_target_limit_is_off():
    assert bh.check_command(f"pytest {_targets(9)}", now=NIGHT, env_allow=False) is None


def test_node_ids_count_toward_the_limit():
    nodes = " ".join(f"tests/test_{i}.py::test_fn" for i in range(1, 10))
    assert bh.check_command(f"pytest {nodes}", now=DAY, env_allow=False) is not None


def test_k_value_is_not_a_target():
    assert bh.check_command(f"pytest -k fast {_targets(8)}", now=DAY, env_allow=False) is None


@pytest.mark.parametrize("sep", [" && ", "; ", "\n", " || "])
def test_targets_of_several_pytest_runs_in_one_command_add_up(sep):
    first = " ".join(f"tests/test_{i}.py" for i in range(1, 6))
    second = " ".join(f"tests/test_{i}.py" for i in range(6, 11))
    reason = bh.check_command(f"pytest {first}{sep}python3 -m pytest {second}", now=DAY, env_allow=False)
    assert reason is not None and "10" in reason


def test_two_small_runs_within_the_limit_pass():
    first = " ".join(f"tests/test_{i}.py" for i in range(1, 5))
    second = " ".join(f"tests/test_{i}.py" for i in range(5, 9))
    assert bh.check_command(f"pytest {first} && pytest {second}", now=DAY, env_allow=False) is None


@pytest.mark.parametrize("cmd", [
    'pytest -k "not zzz"',                      # отрицание выбирает почти всё (наблюдение 14.12)
    'python3 -m pytest -q tests/ -k "not zzz"',
    'pytest -k "not slow and not network"',
    "pytest -k test_",                          # общая приставка всех тестов
    "pytest -k tests_",
    'pytest -k "a or b"',                       # слишком короткие подстроки
    "pytest -k abc",
    'pytest tools/ -k "x"',
])
def test_a_k_filter_that_does_not_narrow_is_a_full_run(cmd):
    reason = bh.check_command(cmd, now=DAY, env_allow=False)
    assert reason is not None and "BLOCKED" in reason


@pytest.mark.parametrize("cmd", [
    "pytest -k test_specific_case",
    'pytest -k "carry and receipt"',
    'pytest -k "receipt or review_lock"',
    'pytest tests/test_a.py -k "not zzz"',     # файл задан: -k лишь сужает целевой прогон
])
def test_a_narrowing_k_filter_still_passes(cmd):
    assert bh.check_command(cmd, now=DAY, env_allow=False) is None


@pytest.mark.parametrize("cmd", [
    'cd /x && python3 -m pytest -q a/test_a.py 2>&1 | grep -E "^F|p"',   # ложный отказ 14.12
    'python3 -m pytest -q a/test_a.py b/test_b.py 2>&1 | grep -E "^FAILED|passed"',
    'pytest a/test_a.py >&2 | grep "x|y"',
    'pytest a/test_a.py 2> err.txt | grep "^E"',
])
def test_a_targeted_run_with_a_redirect_and_a_quoted_pipe_passes(cmd):
    assert bh.check_command(cmd, now=DAY, env_allow=False) is None


@pytest.mark.parametrize("cmd", [
    'python3 -m pytest -q 2>&1 | grep -E "^F|p"',
    'cd /x && python3 -m pytest -q tests/ 2>&1 | grep -E "^F|p"',
    'pytest -q > suite.py 2>&1 | grep "a|b"',
    'pytest 2> a/test_a.py | grep "^x"',                    # цель перенаправления — не тест
])
def test_a_full_run_with_a_redirect_and_a_quoted_pipe_is_still_blocked(cmd):
    reason = bh.check_command(cmd, now=DAY, env_allow=False)
    assert reason is not None and "BLOCKED" in reason
