"""Issue 918: лаунчеры bin/ не оставляют __pycache__ в релизе.

Given/When/Then: процесс с umask 002 импортировал модули из установленного
релиза hw-run — Python создал group-writable `__pycache__`, и `hw-update`
(trusted_binary) заблокировал все обновления. Каждый bin/*-лаунчер, который
запускает `exec python3 ...`, обязан передавать `-B` среди опций интерпретатора,
до пути скрипта или `-c`, чтобы байткод не писался в релиз. Круг 2: парсер
понимает формы `exec env VAR=… python3 ...` и `exec /usr/bin/python3 ...`;
новый лаунчер без `-B` роняет этот тест.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

_PYTHON = re.compile(r"^python(?:3(?:\.\d+)?)?$")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _python_exec_lines(text: str) -> list[list[str]]:
    """Токены каждой exec-строки с интерпретатором Python в шелл-лаунчере:
    `exec python3 ...`, `exec /usr/bin/python3 ...`, `exec env VAR=… python3 ...`."""
    out: list[list[str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("exec"):
            continue
        tokens = stripped.split()
        if _interpreter_index(tokens) is not None:
            out.append(tokens)
    return out


def _interpreter_index(tokens: list[str]) -> int | None:
    """Индекс токена-интерпретатора: первый python-токен после exec
    (env и его VAR=… назначения пропускаем); не python — None."""
    for i, tok in enumerate(tokens[1:], 1):
        if tok == "env" or _ENV_ASSIGN.match(tok):
            continue
        return i if _PYTHON.match(os.path.basename(tok)) else None
    return None


def _dash_b_before_script(tokens: list[str], interp: int) -> bool:
    """""-B обязана быть среди опций интерпретатора — до пути скрипта или -c/-m."""
    body = tokens[interp + 1:]
    for i, tok in enumerate(body):
        if tok in ("-c", "-m") or tok.startswith(('"', "'")) or tok.endswith(".py"):
            return "-B" in body[:i]
    return "-B" in body


def test_bin_python3_launchers_pass_dash_b():
    bin_dir = REPO_ROOT / "bin"
    launchers = sorted(p for p in bin_dir.iterdir() if p.is_file())
    checked: list[str] = []
    for launcher in launchers:
        for tokens in _python_exec_lines(launcher.read_text(encoding="utf-8")):
            assert _dash_b_before_script(tokens, _interpreter_index(tokens)), (
                f"{launcher.name}: `exec ... python3` без -B до пути скрипта или -c — "
                f"запишет __pycache__ в релиз (issue 918): {' '.join(tokens)}"
            )
            checked.append(launcher.name)
    # Защита от пустого прогона: лаунчеры должны существовать и проверяться.
    assert checked, "в bin/ не нашлось ни одного `exec python3` лаунчера"


def test_parser_catches_env_and_absolute_interpreter_forms():
    # `exec env ... python3` и `exec /usr/bin/python3` тоже попадают в проверку.
    assert _python_exec_lines("exec env FOO=1 python3 tools/x.py\n") == [
        ["exec", "env", "FOO=1", "python3", "tools/x.py"]]
    assert _python_exec_lines("exec /usr/bin/python3 -B tools/x.py\n") == [
        ["exec", "/usr/bin/python3", "-B", "tools/x.py"]]
    # Не-python exec (claude, shim) не проверяется.
    assert _python_exec_lines("exec claude --flag\n") == []

    bad = ["exec", "env", "FOO=1", "python3", "tools/x.py"]
    good = ["exec", "/usr/bin/python3", "-B", "-u", "tools/x.py"]
    assert not _dash_b_before_script(bad, _interpreter_index(bad))
    assert _dash_b_before_script(good, _interpreter_index(good))
    assert not _dash_b_before_script(["exec", "python3", "-c", "'…'"], 1)
    assert _dash_b_before_script(["exec", "python3", "-I", "-B", "-c", "'…'"], 1)
