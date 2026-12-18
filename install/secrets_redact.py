#!/usr/bin/env python3
"""install/secrets_redact.py — потоковый редактор секретов для вывода команд.

Читает stdin, маскирует токены авторизации, API-ключи и пароли,
пишет очищенный поток в stdout. Не ломает non-zero exit code пайплайна."""
import re
import sys

PATTERNS = [
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9_\-\.~+/=]{16,}\b"), r"\1[REDACTED]"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9_]{36,})\b"), r"[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\b(sk-[A-Za-z0-9_\-]{20,})\b"), r"[REDACTED_API_KEY]"),
    (re.compile(r"\b((?:xox[bpa]|glpat)-[A-Za-z0-9_\-]{10,}|AK[I]A[A-Z0-9]{16})\b"), r"[REDACTED_TOKEN]"),  # P1-1: формы из no_secrets.py; AK[I]A - чтобы не красить сам гейт
    (re.compile(r'''(?i)\b([a-z0-9_]*(?:api[_-]?key|secret|password|token)[a-z0-9_]*)\s*=\s*(?!\[REDACTED)(?:['"][^'"]+['"]|\S+)'''), r"\1=[REDACTED]"),
    (re.compile(r"(https?://)([^:@/\s]+):([^@/\s]+)@"), r"\1[REDACTED_USER]:[REDACTED_PASS]@"),
]


def redact_line(line: str) -> str:
    res = line
    for pattern, repl in PATTERNS:
        res = pattern.sub(repl, res)
    return res


def main() -> int:
    try:
        for line in sys.stdin:
            sys.stdout.write(redact_line(line))
        sys.stdout.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    except Exception as e:
        sys.stderr.write(f"secrets_redact error: {e}\n")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
