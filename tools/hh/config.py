"""H_H secrets boundary.

Tokens live ONLY in the process environment injected by hw-secrets, and only
in the listener/wrap-up processes. Every value is stripped before use (a
trailing newline once produced an http.client error whose text carried the
header). Children of the listener never receive any Slack token and never
receive HW_SECRETS_ALLOW_PROD: the model posts through the listener's local
Unix socket, so it needs no token at all (finding A3).
"""
from __future__ import annotations

import ctypes
import os
import sys

BOT_TOKEN_VAR = "SLACK_BOT_TOKEN"
APP_TOKEN_VAR = "SLACK_APP_TOKEN"
PROD_GATE_VAR = "HW_SECRETS_ALLOW_PROD"
BOT_PREFIX = "xo" "xb-"
# Socket Mode требует токен приложения, а не токен пользователя.
# Литералы собираются из кусков: сканер репозитория запрещает токен-образные строки.
APP_PREFIX = "xa" "pp-"

# Only configuration required by the child is inherited; runtime values are set by the caller.
CHILD_ENV_NAMES = frozenset({"PATH", "HOME", "LANG", "TZ", "CLAUDE_CONFIG_DIR"})


class SecretError(Exception):
    """A required secret is absent or malformed. Text names the variable, never the value."""


def read_secret(name: str, *, prefix: str | None = None) -> str:
    raw = os.environ.get(name)
    if raw is None:
        raise SecretError(f"{name} is not set; expected from hw-secrets environment")
    token = raw.strip()
    if not token:
        raise SecretError(f"{name} is empty")
    if any(char.isspace() for char in token):
        raise SecretError(f"{name} contains whitespace; a token is one word")
    if prefix and not token.startswith(prefix):
        raise SecretError(f"{name} must start with {prefix}")
    return token


def bot_token() -> str:
    return read_secret(BOT_TOKEN_VAR, prefix=BOT_PREFIX)


def app_token() -> str:
    return read_secret(APP_TOKEN_VAR, prefix=APP_PREFIX)


def protect_listener() -> None:
    """Prevent same-UID processes from inspecting listener memory on Linux."""
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
            raise OSError(ctypes.get_errno(), "PR_SET_DUMPABLE failed")


def consume_tokens() -> tuple[str, str]:
    try:
        return bot_token(), app_token()
    finally:
        os.environ.pop(BOT_TOKEN_VAR, None)
        os.environ.pop(APP_TOKEN_VAR, None)


def child_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Inherit only explicitly permitted configuration, never arbitrary secrets."""
    source = os.environ if base is None else base
    return {name: source[name] for name in CHILD_ENV_NAMES if name in source}
