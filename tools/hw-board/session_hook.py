#!/usr/bin/env python3
"""Optional session hook for Claude Code, Codex and AGY. Install explicitly; this file
does not change settings."""
import json
import os
from pathlib import Path
import subprocess
import sys

import hw_board

# (session variable, Shell): without a session in the payload the first non-empty one
# decides — the same order as the hw-run job owner (tools/hw-run/wrap/hw_run_view.py).
SHELL_SESSION_VARS = (('ANTIGRAVITY_CONVERSATION_ID', 'agy'), ('CODEX_THREAD_ID', 'codex'),
                      ('CODEX_SESSION_ID', 'codex'), ('CLAUDE_CODE_SESSION_ID', 'claude'))
PULSE_EVENTS = ('PostToolUse', 'UserPromptSubmit', 'Stop', 'PreInvocation')


def git(cwd, *args):
    try:
        p = subprocess.run(['git', '-C', cwd, *args], capture_output=True, text=True, timeout=3,
                           env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'})
        return p.stdout.strip() if p.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        return ''


def session(data, env=os.environ):
    """(kind, id) of the session the payload names, else the one the Shell variables
    name; None when neither does. The payload wins: a worker started from another Shell
    inherits its variable but keeps the payload of its own. A Claude-shaped payload is
    Codex when the shell marker or a Codex session variable is present, unless an
    unmarked payload matches the Claude session variable."""
    conversation = data.get('conversationId')
    if conversation:
        return 'agy-session', 'agy:' + hw_board.identifier(conversation)
    sid = data.get('session_id')
    if sid:
        nested_claude = 'HW_BOARD_SHELL' not in env and sid == env.get('CLAUDE_CODE_SESSION_ID')
        shell = ('codex' if not nested_claude and (env.get('HW_BOARD_SHELL') == 'codex'
                 or 'CODEX_THREAD_ID' in env or 'CODEX_SESSION_ID' in env) else 'claude')
        return f'{shell}-session', shell + ':' + hw_board.identifier(sid)
    for name, shell in SHELL_SESSION_VARS:
        value = env.get(name)
        if value:
            return f'{shell}-session', shell + ':' + hw_board.identifier(value)
    return None


def _first(value):
    """First string of a list (AGY workspacePaths), else empty."""
    return value[0] if isinstance(value, list) and value and isinstance(value[0], str) else ''


def main():
    agy = False
    try:
        raw = sys.stdin.read(65537)
        if len(raw) > 65536:
            return 0
        data = json.loads(raw)
        agy = agy or 'hookEventName' in data or 'conversationId' in data
        found = session(data)
        if found is None:
            return 0
        kind, id = found
        agy = agy or kind == 'agy-session'
        owner = hw_board.identifier(os.environ.get('HW_BOARD_OWNER') or id)
        event = (data.get('hook_event_name') or data.get('hookEventName')
                 or os.environ.get('ORCA_ANTIGRAVITY_EVENT'))
        if event == 'SessionStart':
            cwd = hw_board.field(data.get('cwd') or _first(data.get('workspacePaths'))
                                 or str(Path.cwd()))
            common = git(cwd, 'rev-parse', '--path-format=absolute', '--git-common-dir')
            repo = str(Path(common).parent) if common else cwd
            hw_board.register(kind, id, repo=repo,
                              branch=git(cwd, 'branch', '--show-current'), worktree=cwd, owner=owner)
        elif event in PULSE_EVENTS:
            # Stop ends a turn, not a session. Do not release a still-open session.
            hw_board.pulse(id, owner)
        elif event == 'SessionEnd':
            hw_board.pulse(id, owner, close=True)
    except (OSError, ValueError, TypeError, AttributeError, hw_board.sqlite3.Error):
        print('hw-board hook: unavailable', file=sys.stderr)
    finally:
        if agy:
            print('{}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
