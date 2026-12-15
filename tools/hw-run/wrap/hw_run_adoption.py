"""Local Orca identity proof and the read side of B4 recipient adoption."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
from typing import NamedTuple


SESSION_ID = re.compile(r'[A-Za-z0-9._-]{1,64}')
ADOPTION_SETTLE_GRACE_S = 15  # bounded local task/board locks and final receipt after Orca returns
ADOPTIONS_SQL = '''CREATE TABLE IF NOT EXISTS chat_adoptions (
    id TEXT PRIMARY KEY, profile TEXT NOT NULL, target TEXT NOT NULL, task TEXT,
    board_id TEXT, deadline REAL NOT NULL, orca_id TEXT, worktree TEXT,
    owner TEXT, message_id TEXT)'''
PROVIDERS = {'claude': ('claude', 'claude-sdk'), 'codex': ('codex', 'codex-app-server'),
             'antigravity': ('agy', 'acp')}
IDENTITY_FIELDS = (
    'schemaVersion', 'sessionId', 'provider', 'location.workspaceId', 'location.executionHostId',
    'location.wslDistro', 'lease.sessionId', 'lease.runtimeKind', 'lease.claimStatus',
    'lease.handoffStage', 'lease.unreconciled', 'lease.deathEvidence.kind', 'lease.runtimeFence',
    'lease.provenHandleLinkId', 'providerHandleChain[#-1].linkId', 'providerHandleChain[#-1].mintedAtFence',
    'providerHandleChain[#-1].handle.agent', 'providerHandleChain[#-1].handle.transport',
    'providerHandleChain[#-1].handle.nativeId', 'providerHandleChain[#-1].handle.provider',
    'providerHandleChain[#-1].handle.sessionId', 'providerHandleChain[#-1].handle.threadId',
    'lease.ownerProcess.pid', 'lease.ownerProcess.processStartTimeMs',
    'conversationCommand.command', 'conversationCommand.phase', 'conversationCommand.replacementSessionId',
)
IDENTITY_COLUMNS = ', '.join(f"json_extract(record_json, '$.{field}')" for field in IDENTITY_FIELDS)


class Identity(NamedTuple):
    orca_id: str
    worktree: str
    owner: str
    pid: int | None
    started_ms: int | None


def orca_cli_command() -> str:
    if command := os.environ.get('ORCA_CLI_COMMAND'):
        return command
    if os.environ.get('ORCA_DEV_REPO_ROOT'):
        return 'orca-dev'
    return 'orca-ide' if sys.platform == 'linux' else 'orca'


def profile_path() -> Path | None:
    # Same Linux default as the installed Orca CLI. Never search arbitrary profiles.
    raw = os.environ.get('ORCA_USER_DATA_PATH')
    if not raw and sys.platform == 'linux':
        raw = str(Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'orca')
    try:
        return Path(raw).resolve() if raw and Path(raw).is_absolute() else None
    except (OSError, RuntimeError):
        return None


def board_path() -> Path:
    return Path(os.environ.get('HW_BOARD_DB') or
                Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'hw-board/board.db')


def _field(record, path):
    for key in path.split('.'):
        if key.endswith('[#-1]'):
            chain = record.get(key[:-5]) if isinstance(record, dict) else None
            record = chain[-1] if isinstance(chain, list) and chain else None
        else:
            record = record.get(key) if isinstance(record, dict) else None
    return record


def _sqlite_rows(path: Path, sid: str | None):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        return
    # SQLite's read-only WAL access must not create missing sidecars in the Orca profile.
    with path.open('rb') as handle:
        header = handle.read(20)
    if header[18:20] == b'\x02\x02' and not all(
            Path(f'{path}-{suffix}').is_file() for suffix in ('wal', 'shm')):
        return
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
        conn.execute('PRAGMA trusted_schema=OFF')
        yield from conn.execute(f'''SELECT session_id, {IDENTITY_COLUMNS} FROM agent_session_records
            WHERE json_valid(record_json) AND (? IS NULL OR session_id=?)''', (sid, sid))


def _identity_rows(profile: Path, sid: str | None):
    # Installed 1.4.274 uses the domain DB; the local source revision uses JSON.
    # Never fall back to a possibly stale JSON copy if a domain DB is present.
    sql = profile / 'agent-session-domain.db'
    if sql.exists() or sql.is_symlink():
        yield from _sqlite_rows(sql, sid)
        return
    try:
        path = profile / 'agent-sessions/agent-sessions.json'
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return
            limit = 16 * 1024 * 1024
            raw = handle.read(limit + 1)
        if len(raw) > limit:
            return
        payload = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return
    records = _field(payload, 'records')
    if (_field(payload, 'schemaVersion') != 2 or _field(payload, 'hostId') != 'local'
            or not isinstance(records, dict)):
        return
    for key, record in records.items():
        if sid is None or sid == key:
            yield (key, *(_field(record, field) for field in IDENTITY_FIELDS))


def identities(profile: Path, sid: str | None = None, *, for_delivery=False):
    """Project only verified native leases; never select prompt, auth, or environment fields."""
    try:
        for (key, version, session, provider, worktree, host, wsl, lease_session, runtime, status,
             stage, unreconciled, death, fence, proven, link, minted, agent, transport, native_id,
             legacy_provider, claude_id, codex_id, pid, started, command, phase,
             replacement) in _identity_rows(profile, sid):
            if for_delivery and command == 'clear' and phase == 'committed' and replacement:
                continue  # Orca mail would be redirected to an unadopted successor.
            if (version != 2 or not isinstance(key, str) or not SESSION_ID.fullmatch(key)
                    or session != key or lease_session != key or host != 'local' or wsl is not None
                    or not isinstance(worktree, str) or not worktree or runtime != 'native' or status != 'live'
                    or stage is not None or unreconciled or death is not None or type(fence) is not int
                    or not isinstance(link, str) or not link or link != proven or minted != fence
                    or not isinstance(provider, str) or provider not in PROVIDERS):
                continue
            shell, expected_transport = PROVIDERS[provider]
            if agent != provider or transport != expected_transport:
                if agent is not None or transport is not None or legacy_provider != provider or shell == 'agy':
                    continue
                native_id = codex_id if shell == 'codex' else claude_id
            if isinstance(native_id, str) and SESSION_ID.fullmatch(native_id):
                yield Identity(key, worktree, f'{shell}:{native_id}',
                               pid if type(pid) is int else None, started if type(started) is int else None)
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        return


def _ancestors():
    """Read only PID ancestry/start time, never argv, environ, or spawn tokens."""
    if not Path('/proc/stat').is_file():
        return {}
    try:
        boot = int(next(line.split()[1] for line in Path('/proc/stat').read_text().splitlines()
                        if line.startswith('btime ')))
        hz = os.sysconf('SC_CLK_TCK')
        pid, result = os.getppid(), {}
        while pid > 1 and pid not in result:
            fields = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
            result[pid] = boot * 1000 + int(fields[19]) * 1000 // hz
            pid = int(fields[1])
        return result
    except (OSError, ValueError, StopIteration, IndexError):
        return {}


def recipient_owner(profile: Path, ambient: str | None) -> str | None:
    """Hold the first ordinary call until the sender settles the launch receipt."""
    orca_id = os.environ.get('ORCA_AGENT_SESSION_ID') or None
    if orca_id is not None and not SESSION_ID.fullmatch(orca_id):
        return ambient
    db = board_path().absolute()
    stop_at = time.monotonic() + 60 + ADOPTION_SETTLE_GRACE_S
    while True:
        try:
            info = db.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return ambient
            with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
                rows = conn.execute('''SELECT target,deadline,orca_id,worktree,owner FROM chat_adoptions
                    WHERE profile=? AND (orca_id IS NULL OR ? IS NULL OR orca_id=? OR owner=?)''',
                                    (str(profile), orca_id, orca_id, ambient)).fetchall()
        except sqlite3.OperationalError as exc:
            # Final adoption may briefly hold the exclusive board lock. Do not skip its binding.
            if (getattr(exc, 'sqlite_errorcode', 0) & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return ambient
            remaining = stop_at - time.monotonic()
            if remaining <= 0:
                return ambient
            time.sleep(min(0.05, remaining))
            continue
        except (OSError, sqlite3.Error):
            return ambient
        if not rows:
            return ambient
        ancestors = _ancestors() if not orca_id and ambient is None else {}
        candidates = [i for i in identities(profile, orca_id) if (
            (orca_id and ambient in (None, f'orca:{orca_id}', i.owner))
            or (not orca_id and (ambient == i.owner or (
                i.pid in ancestors and i.started_ms is not None and abs(ancestors[i.pid] - i.started_ms) <= 10))))]
        identity = candidates[0] if len(candidates) == 1 else None
        if identity and any((sid, worktree, owner) == identity[:3] for _, _, sid, worktree, owner in rows):
            return identity.owner
        # An injected Orca id can arrive before the provider records its native id. It can
        # wait, but it does not own anything without the later exact store/receipt match.
        if identity is None and not orca_id:
            return ambient
        target = identity.owner.split(':', 1)[0] if identity else None
        pending = any(sid is None and (target is None or target == shell) and time.time() < deadline
                      for shell, deadline, sid, _, _ in rows)
        if not pending or time.monotonic() >= stop_at:
            if orca_id and any(owner is not None and owner == ambient for _, _, _, _, owner in rows):
                # A stale provider variable must not claim a binding proved for another Orca chat.
                return f'orca:{orca_id}'
            return ambient
        time.sleep(0.05)
