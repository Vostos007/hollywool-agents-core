#!/usr/bin/env python3
"""hooks/noise_rewrite.py — PreToolUse:Bash переписывание шумных команд.

Реализует требования CANON.md («Хуки»):
1. Единственный переписывающий хук на PreToolUse:Bash.
2. Объявляет, что изменил, через additionalContext.
3. Переписывание строго идемпотентно.
4. Никогда не сужает набор проверяемых тестов (запрет -x, -k, -m, --deselect).
5. Fail-open: при любой внутренней ошибке код 0 и исходный ввод."""
import json
import os
import re
import shlex
import sys
from pathlib import Path

from tool_payload import format_pretool_rewrite, is_agy_payload, normalize

ROOT = Path(__file__).resolve().parents[1]
LOG_FILE = Path.home() / ".claude" / "token-contour.noise.log"

BYPASS_ENV = "HOLLYWOOL_NOISE_RAW"
CI_MARKERS = (".github/checks", "gate-check", "GATES.md")
REDACT_SCRIPT = ROOT / "install" / "secrets_redact.py"
sys.path.insert(0, str(ROOT / "install"))
try:  # P0-4 + GC6 (fail-open): редактор объявления не должен ломать хук, если файла фильтра нет
    from secrets_redact import redact_line
except ImportError:
    def redact_line(line: str) -> str:
        return line

ALLOWLIST_SECRET_PATTERNS = [
    r"^\s*env(\s+|$)",
    r"^\s*printenv(\s+|$)",
    r"^\s*cat\s+.*\b(\.env|credentials|secret|id_rsa|id_ed25519)(\.[a-zA-Z0-9]+)?\b",
    r"^\s*curl\s+.*(-H|--header)\s+['\"][^'\"]*(?:auth|bearer|token)[^'\"]*['\"]",
]


def _log(msg: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except OSError:
        pass


def is_ci_command(cmd: str) -> bool:
    return any(marker in cmd for marker in CI_MARKERS)


def is_raw_bypass(cmd: str) -> bool:
    if os.environ.get(BYPASS_ENV) == "1":
        return True
    if f"{BYPASS_ENV}=1" in cmd:
        return True
    return False


_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON_RE = re.compile(r"^(?:\S*/)?python[0-9.]*$")
_BARE_RE = re.compile(r"^[A-Za-z0-9_./=:@+,%-]+$")
_AMBIGUOUS = ("$(", "`", "$'", "<<", "\\")


def _scan(cmd: str):
    """Сегменты команды как списки слов (сырой_текст, начало, конец); None при неясности.

    Разделители `;`, `&`, `|` - только вне кавычек. Незакрытая кавычка, скобки, группы и
    комментарий - None: такую команду не переписываем.
    """
    segments, words = [], []
    start, i, n = None, 0, len(cmd)

    def end_word(at):
        nonlocal start
        if start is not None:
            words.append((cmd[start:at], start, at))
            start = None

    while i < n:
        ch = cmd[i]
        if ch in "'\"":
            j = cmd.find(ch, i + 1)
            if j < 0:
                return None
            if start is None:
                start = i
            i = j + 1
            continue
        if ch in " \t":
            end_word(i)
        elif ch in ";&|":
            end_word(i)
            segments.append(words)
            words = []
        elif ch in "(){}#":
            return None
        elif start is None:
            start = i
        i += 1
    end_word(n)
    segments.append(words)
    return segments


def _pytest_insert_at(words: list) -> int:
    """Позиция после слова pytest, если оно голое и стоит на месте команды; иначе -1."""
    i = 0
    while i < len(words) and _ASSIGN_RE.match(words[i][0]):
        i += 1
    if i >= len(words):
        return -1

    def bare(k, text=None):
        w = words[k][0]
        return _BARE_RE.match(w) is not None and (text is None or w == text)

    first = words[i][0]
    if bare(i) and (first == "pytest" or first.endswith("/pytest")):
        return words[i][2]
    if (bare(i) and _PYTHON_RE.match(first) and i + 2 < len(words)
            and bare(i + 1, "-m") and bare(i + 2, "pytest")):
        return words[i + 2][2]
    return -1


def rewrite_pytest(cmd: str) -> tuple[str, bool]:
    # Только когда pytest - сама команда сегмента: не `grep -v pytest`, не `echo pytest`.
    # При любой неоднозначности команда не меняется (Codex 10.11): подстановки, ANSI-C
    # кавычки, heredoc, обратная косая и непарные кавычки - без переписывания.
    if any(mark in cmd for mark in _AMBIGUOUS):
        return cmd, False
    try:
        shlex.split(cmd, posix=True)
    except ValueError:
        return cmd, False
    segments = _scan(cmd)
    if segments is None:
        return cmd, False
    for words in segments:
        at = _pytest_insert_at(words)
        if at == -1:
            continue
        seg = cmd[words[0][1]:words[-1][2]]
        if "--collect-only" in seg or re.search(r"(^|\s)--co(\s|$)", seg):
            return cmd, False
        has_q = bool(re.search(r"(^|\s)(-q|--quiet)(\s|$)", seg))
        has_tb = "--tb=" in seg or "--tb " in seg
        has_rf = bool(re.search(r"(^|\s)-r[a-zA-Z]*f", seg))
        if has_q and (has_tb or has_rf):
            return cmd, False
        flags = []
        if not has_q:
            flags.append("-q")
        if not has_tb:
            flags.append("--tb=short")
        if not has_rf:
            flags.append("-rf")
        return cmd[:at] + " " + " ".join(flags) + cmd[at:], True
    return cmd, False


def rewrite_tail(cmd: str) -> tuple[str, bool]:
    tokens = cmd.strip().split()
    if not tokens or tokens[0] != "tail":
        return cmd, False
    if any(tok in ("-n", "-N", "--lines") or tok.startswith(("-n", "-N")) or re.fullmatch(r"-\d+", tok)
           for tok in tokens[1:]):
        return cmd, False
    new_tokens = tokens[:1] + ["-n", "100"] + tokens[1:]
    return " ".join(new_tokens), True


def rewrite_journalctl(cmd: str) -> tuple[str, bool]:
    tokens = cmd.strip().split()
    if not tokens or tokens[0] != "journalctl":
        return cmd, False
    if any(tok in ("-n", "--lines") or tok.startswith("-n") for tok in tokens[1:]):
        return cmd, False
    return f"{cmd.strip()} -n 100", True


def rewrite_log_show(cmd: str) -> tuple[str, bool]:
    tokens = cmd.strip().split()
    if len(tokens) >= 2 and tokens[0] == "log" and tokens[1] == "show":
        if not any(tok.startswith("--last") or tok.startswith("--predicate") for tok in tokens[2:]):
            return f"{cmd.strip()} --last 5m", True
    return cmd, False


def rewrite_cat_log(cmd: str) -> tuple[str, bool]:
    pattern = r"^(\s*cat\s+)(.*\.(?:log|out|err))(\s*)$"
    m = re.match(pattern, cmd.strip())
    if m:
        log_file = m.group(2).strip()
        return f"tail -n 100 {log_file}", True
    return cmd, False


def rewrite_git_log(cmd: str) -> tuple[str, bool]:
    tokens = cmd.strip().split()
    if len(tokens) >= 2 and tokens[0] == "git" and tokens[1] == "log":
        has_limit = any(
            tok.startswith("-n") or tok.startswith("--max-count") or (tok.startswith("-") and tok[1:].isdigit())
            for tok in tokens[2:]
        )
        if not has_limit:
            new_tokens = tokens[:2] + ["-n", "20"] + tokens[2:]
            return " ".join(new_tokens), True
    return cmd, False


def rewrite_git_diff(cmd: str) -> tuple[str, bool]:
    tokens = cmd.strip().split()
    if len(tokens) >= 2 and tokens[0] == "git" and tokens[1] == "diff":
        has_stat = any(tok in ("--stat", "--shortstat", "--name-only", "--name-status") for tok in tokens[2:])
        has_path = any(not tok.startswith("-") and tok not in ("HEAD", "main", "master", "origin/main") for tok in tokens[2:])
        if not has_stat and not has_path:
            new_tokens = tokens[:2] + ["--stat"] + tokens[2:]
            return " ".join(new_tokens), True
    return cmd, False


def rewrite_secrets_allowlist(cmd: str) -> tuple[str, bool]:
    if "secrets_redact.py" in cmd:
        return cmd, False
    for pat in ALLOWLIST_SECRET_PATTERNS:
        if re.search(pat, cmd, re.IGNORECASE):
            redactor = f'python3 "{REDACT_SCRIPT}"'
            pipeline = f"{cmd.strip()} 2>&1 | {redactor}; rc=${{PIPESTATUS[0]}}; exit $rc"
            return f"bash -o pipefail -c {shlex.quote(pipeline)}", True
    return cmd, False


def rewrite_command(cmd: str) -> tuple[str, bool]:
    if not cmd or not cmd.strip():
        return cmd, False
    if "\n" in cmd:  # P0-3: heredoc и продолжения строки - split()/join() разрушили бы команду
        return cmd, False
    if is_raw_bypass(cmd) or is_ci_command(cmd):
        return cmd, False

    for func in (
        rewrite_pytest,
        rewrite_tail,
        rewrite_journalctl,
        rewrite_log_show,
        rewrite_cat_log,
        rewrite_git_log,
        rewrite_git_diff,
        rewrite_secrets_allowlist,
    ):
        new_cmd, changed = func(cmd)
        if changed:
            return new_cmd, True

    return cmd, False


def main() -> int:
    payload = None

    def allow() -> None:
        print(json.dumps({"decision": "allow"} if is_agy_payload(payload) else {}))

    try:
        raw_input = sys.stdin.read()
        if not raw_input.strip():
            allow()
            return 0
        payload = json.loads(raw_input)
        if not isinstance(payload, dict):
            allow()
            return 0
    except Exception as e:
        _log(f"noise_rewrite payload parse error: {e}")
        allow()
        return 0

    if not is_agy_payload(payload) and payload.get("tool_name") != "Bash":
        allow()
        return 0
    parsed = normalize(payload)
    command = parsed.command
    if not parsed.shell or not command or parsed.malformed:
        allow()
        return 0

    rewritten, changed = rewrite_command(command)
    if not changed or rewritten == command:
        allow()
        return 0

    response = format_pretool_rewrite(payload, rewritten) or {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": {
                "command": rewritten
            },
            "additionalContext": f"команда переписана: было '{redact_line(command)}' стало '{redact_line(rewritten)}'"
        }
    }
    print(json.dumps(response, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
