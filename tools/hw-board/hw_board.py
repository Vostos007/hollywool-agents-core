#!/usr/bin/env python3
"""Local activity projection and advisory leases, not a task scheduler.

Native Task/Dispatch/job IDs remain authoritative. All writers are the same OS
user; owner checks prevent accidents, not attacks by that user. Reads never
repair receipts, create a database, kill processes or remove worktrees.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import time

KINDS = ('claude-session', 'codex-session', 'agy-session', 'hw-run-job', 'orca-task')
LEASE_SECONDS = 1800
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/#-]{0,159}\Z')
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools' / 'hw-run'))
from hw_redact import auto_owner, redact
from hw_process import process_alive
sys.path.insert(0, str(ROOT / 'tools' / 'hw-run' / 'wrap'))
from hw_run_adoption import ADOPTIONS_SQL, board_path as db_path


class Refused(ValueError):
    pass


def visible(value, limit=180):
    text = redact(str(value or '-'))
    text = re.sub(r'[^\s@]+@[^\s@]+', '[email]', text)
    return ''.join(c if c.isprintable() else ' ' for c in text)[:limit]


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise Refused('invalid id or owner')
    return value


def field(value):
    if not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value):
        raise Refused('invalid field')
    return value


def entity(value):
    field(value)
    if value.startswith('worktree:'):
        path = value[len('worktree:'):]
        if not Path(path).is_absolute():
            raise Refused('worktree requires an absolute path')
        return 'worktree:' + str(Path(path).resolve())
    if value.startswith('pr:'):
        if not re.fullmatch(r'pr:[A-Za-z0-9._/-]+#[1-9][0-9]*', value):
            raise Refused('invalid PR entity')
    elif not re.fullmatch(r'[A-Za-z0-9._/-]+:[A-Za-z0-9._/-]+', value):
        raise Refused('expected repo:branch, pr:repo#N or worktree:path')
    return value


def _safe_path(path):
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise Refused('board path must not contain symlinks')
    if path.exists():
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise Refused('board must be a private regular file owned by this user')


@contextlib.contextmanager
def connect(*, write=False, handoff=False, check_interrupt=None, reserve_owner=False):
    path = db_path().absolute()
    _safe_path(path)
    if not write and not path.exists():
        yield None
        return
    if write:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        # Exclusive creation avoids chmod of an unrelated pre-existing file.
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        except FileExistsError:
            pass
        _safe_path(path)
    uri = path.as_uri() + ('?mode=rw' if write or reserve_owner else '?mode=ro')
    connection = sqlite3.connect(uri, uri=True, timeout=1 if reserve_owner else 5)
    connection.row_factory = sqlite3.Row
    try:
        if reserve_owner:
            # Keep claim transfers out of the short interval between route proof and send.
            connection.execute('BEGIN IMMEDIATE')
        if write:
            # In rollback-journal mode a handoff also needs to exclude readers at commit.
            connection.execute('BEGIN EXCLUSIVE' if handoff else 'BEGIN IMMEDIATE')
            if check_interrupt is not None:
                check_interrupt()
            connection.execute('''CREATE TABLE IF NOT EXISTS entries (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, repo TEXT NOT NULL,
                branch TEXT NOT NULL, worktree TEXT NOT NULL, task TEXT NOT NULL,
                owner TEXT NOT NULL, status TEXT NOT NULL,
                heartbeat REAL NOT NULL, claims TEXT NOT NULL)''')
            connection.execute('''CREATE TABLE IF NOT EXISTS claims (
                entity TEXT PRIMARY KEY, owner TEXT NOT NULL)''')
        yield connection
        if write:
            if check_interrupt is not None:
                check_interrupt()
            connection.commit()
    except BaseException:
        if write:
            connection.rollback()
        raise
    finally:
        connection.close()


def register(kind, id, repo='', branch='', worktree='', task='', owner='', claims=()):
    identifier(id)
    identifier(owner)
    if kind not in KINDS:
        raise Refused('invalid kind')
    fields = [field(s) for s in (repo, branch, worktree, task)]
    claims = sorted({entity(c) for c in claims})
    if len(claims) > 100:
        raise Refused('too many claims')
    with connect(write=True) as c:
        previous = c.execute('SELECT * FROM entries WHERE id=?', (id,)).fetchone()
        if previous and (previous['kind'] != kind or previous['owner'] != owner):
            raise Refused('id already belongs to ' + visible(previous['owner']))
        if (previous and id == owner and c.execute("SELECT 1 FROM sqlite_schema WHERE name='chat_adoptions'").fetchone()
                and c.execute('SELECT 1 FROM chat_adoptions WHERE owner=? AND board_id IS NOT NULL', (id,)).fetchone()):
            # SessionStart can run again after adoption; it must not erase the task or claims.
            fields = [previous[key] or value for key, value in zip(('repo', 'branch', 'worktree', 'task'), fields)]
            claims = sorted(set(json.loads(previous['claims'])) | set(claims))
        c.execute('''INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(id) DO UPDATE SET repo=excluded.repo, branch=excluded.branch,
                     worktree=excluded.worktree, task=excluded.task, status=excluded.status,
                     heartbeat=excluded.heartbeat, claims=excluded.claims''',
                  (id, kind, *fields, owner, 'running', time.time(), json.dumps(claims)))


def pulse(id, owner, *, close=False):
    identifier(id)
    identifier(owner)
    with connect(write=True) as c:
        row = c.execute('SELECT * FROM entries WHERE id=?', (id,)).fetchone()
        if row is None or row['owner'] != owner:
            raise Refused('unknown record or different owner')
        if row['status'] == 'closed' and not close:
            raise Refused('closed record requires register')
        c.execute('UPDATE entries SET heartbeat=?,status=? WHERE id=?',
                  (time.time(), 'closed' if close else 'running', id))
        if close:
            c.execute('DELETE FROM claims WHERE owner=?', (id,))


def handoff(id, from_owner, to_owner, *, to_kind=None, restore_status=None, restore_heartbeat=None,
            check_interrupt=None):
    for value in (id, from_owner, to_owner):
        identifier(value)
    if to_kind is not None and to_kind not in KINDS:
        raise Refused('invalid kind')
    if restore_status not in (None, 'running', 'closed'):
        raise Refused('invalid restore status')
    if restore_heartbeat is not None and not math.isfinite(restore_heartbeat):
        raise Refused('invalid restore heartbeat')
    restoring = restore_status is not None or restore_heartbeat is not None
    with connect(write=True, handoff=True, check_interrupt=check_interrupt) as c:
        row = c.execute('SELECT * FROM entries WHERE id=?', (id,)).fetchone()
        if row is None:
            raise Refused('unknown record')
        now = time.time()
        if row['owner'] != from_owner:
            if restoring:
                raise Refused('record belongs to ' + visible(row['owner']))
            if row['status'] == 'running' and now - row['heartbeat'] < LEASE_SECONDS:
                raise Refused('active record belongs to ' + visible(row['owner']))
        kind = to_kind or row['kind']
        c.execute('UPDATE entries SET owner=?,kind=?,status=?,heartbeat=? WHERE id=?',
                  (to_owner, kind, restore_status or 'running',
                   now if restore_heartbeat is None else restore_heartbeat, id))
        return {'id': id, 'from_owner': row['owner'], 'previous_kind': row['kind'],
                'previous_status': row['status'], 'previous_heartbeat': row['heartbeat'],
                'to_owner': to_owner, 'kind': kind}


def begin_adoption(launch, profile, target, task, board_id, deadline, *, check_interrupt):
    with connect(write=True, handoff=True, check_interrupt=check_interrupt) as c:
        c.execute(ADOPTIONS_SQL)
        c.execute('''INSERT INTO chat_adoptions (id,profile,target,task,board_id,deadline)
                     VALUES (?,?,?,?,?,?)''', (launch, str(profile), target, task, board_id, deadline))


def discard_adoption(launch):
    with connect(write=True, handoff=True) as c:
        if c.execute("SELECT 1 FROM sqlite_schema WHERE name='chat_adoptions'").fetchone():
            c.execute('DELETE FROM chat_adoptions WHERE id=? AND orca_id IS NULL', (launch,))


def confirm_adoption(launch, staged_owner, identity, message_id, *, check_interrupt):
    """Publish the binding in the same transaction that moves the board record and claims."""
    with connect(write=True, handoff=True, check_interrupt=check_interrupt) as c:
        pending = c.execute('SELECT * FROM chat_adoptions WHERE id=? AND orca_id IS NULL', (launch,)).fetchone()
        if (pending is None or time.time() >= pending['deadline']
                or pending['target'] != identity.owner.split(':', 1)[0]):
            raise Refused('recipient launch not pending')
        # A fresh chat cannot already have adopted another launch.
        if c.execute('SELECT 1 FROM chat_adoptions WHERE profile=? AND orca_id=?',
                     (pending['profile'], identity.orca_id)).fetchone():
            raise Refused('recipient session already adopted')
        if (board_id := pending['board_id']) is not None:
            native_id = identifier(identity.owner)
            row = c.execute('SELECT * FROM entries WHERE id=?', (board_id,)).fetchone()
            if row is None or row['owner'] != staged_owner or row['status'] != 'running':
                raise Refused('the transferred board record changed before adoption')
            registered = (c.execute('SELECT * FROM entries WHERE id=?', (native_id,)).fetchone()
                          if native_id != board_id else None)
            claims = set(json.loads(row['claims']))
            if registered is not None:
                if registered['kind'] != row['kind'] or registered['owner'] != native_id:
                    raise Refused('native board id already belongs to a different owner')
                claims.update(json.loads(registered['claims']))
                c.execute('DELETE FROM entries WHERE id=?', (native_id,))
            c.execute('UPDATE claims SET owner=? WHERE owner=?', (native_id, board_id))
            c.execute('UPDATE entries SET id=?, owner=?, claims=?, heartbeat=? WHERE id=?',
                      (native_id, native_id, json.dumps(sorted(claims)), time.time(), board_id))
        c.execute('''UPDATE chat_adoptions SET orca_id=?,worktree=?,owner=?,message_id=? WHERE id=?''',
                  (identity.orca_id, identity.worktree, identity.owner, message_id, launch))


def claim(target, owner):
    target = entity(target)
    identifier(owner)
    now = time.time()
    with connect(write=True) as c:
        actor = c.execute('SELECT status,heartbeat FROM entries WHERE id=?', (owner,)).fetchone()
        if actor is None or actor['status'] != 'running' or not 0 <= now - actor['heartbeat'] <= LEASE_SECONDS:
            raise Refused('claim owner must be a live registered id')
        held = c.execute('''SELECT claims.owner,entries.heartbeat,entries.status
                            FROM claims LEFT JOIN entries ON entries.id=claims.owner
                            WHERE entity=?''', (target,)).fetchone()
        if (held and held['owner'] != owner and held['status'] == 'running'
                and now - held['heartbeat'] <= LEASE_SECONDS):
            raise Refused('claimed by ' + visible(held['owner']))
        c.execute('INSERT INTO claims VALUES (?,?) ON CONFLICT(entity) DO UPDATE SET owner=excluded.owner',
                  (target, owner))
    return target


def records(repo=None):
    with connect() as c:
        if c is None:
            return []
        sql = 'SELECT * FROM entries'
        rows = c.execute(sql + (' WHERE repo=?' if repo else '') + ' ORDER BY heartbeat DESC,id',
                         (repo,) if repo else ()).fetchall()
        held = c.execute('SELECT entity,owner FROM claims').fetchall()
    result = []
    for row in rows:
        r = dict(row)
        r['claims'] = sorted(set(json.loads(r['claims'])) | {h['entity'] for h in held if h['owner'] == r['id']})
        result.append(r)
    return result


def bounded(lines, limit):
    if len(lines) > limit:
        lines = lines[:limit - 1] + [f'... {len(lines) - limit + 1} more']
    return '\n'.join(visible(line) for line in lines)


def listing(repo=None):
    rows = records(repo)
    lines = ['kind | id | repo | branch/worktree | task | owner | status | age(s) | claims']
    now = time.time()
    for r in rows:
        lines.append(' | '.join(str(x) for x in (r['kind'], r['id'], r['repo'], r['branch'] or r['worktree'],
                     r['task'], r['owner'], r['status'], int(now - r['heartbeat']), ','.join(r['claims']))))
    return bounded(lines if rows else ['board: no records'], 10)


def owner_search(word, repo=None):
    """Живые держатели по подстроке в заявках, task и ветке (без сети, только чтение).

    Возвращает (текст, найдено). Ищет без учёта регистра по записям со статусом running
    и свежим пульсом; закрытая или протухшая запись владельцем не считается.
    """
    needle = str(word or '').strip().lower()
    if not needle:
        raise Refused('empty search word')
    rows = records(repo)
    now = time.time()
    lines = []
    for r in rows:
        if r['status'] != 'running' or not 0 <= now - r['heartbeat'] <= LEASE_SECONDS:
            continue
        haystack = [r['branch'] or '', r['task'] or '', *r['claims']]
        if any(needle in str(value).lower() for value in haystack):
            # Владелец и id записи расходятся (регистрация координатором или
            # hw-board handoff): показываем оба — заявка числится за записью id,
            # текущий держатель в owner (ревью PR #796, п.10).
            holder = r['owner'] if r['owner'] == r['id'] else f"{r['owner']} (id: {r['id']})"
            lines.append(' | '.join(str(x) for x in (
                r['repo'], holder, r['branch'], ','.join(r['claims']) or '-')))
    header = 'repo | owner | branch | claims'
    return bounded([header] + lines, 10), bool(lines)


def _read_json(path):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
            return {}
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def orphan_jobs():
    root = Path(os.environ.get('HW_RUN_JOBS') or
                Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state') / 'hw-run' / 'jobs')
    found = []
    for path in sorted(root.glob('job-*/status.json')):
        if path.parent.is_symlink():
            continue
        status = _read_json(path)
        if (status.get('state') in ('running', 'starting')
                and type(status.get('runner_pid')) is int and status['runner_pid'] > 0
                and not process_alive(status['runner_pid'], status.get('runner_start'))):
            found.append(f'orphan-job {visible(path.parent.name)} runner={status["runner_pid"]}')
    return found


def process_cwds():
    """Only PID/cwd: never inspect command lines or environment."""
    found = set()
    uncertain = False
    for p in Path('/proc').glob('[0-9]*/cwd'):
        try:
            found.add(os.readlink(p))
        except FileNotFoundError:
            pass
        except PermissionError:
            # Other users may be inaccessible. Do not declare their trees idle.
            uncertain = True
        except OSError:
            uncertain = True
    return found, uncertain


def worktrees(rows):
    roots = {r['worktree'] for r in rows if r['worktree']} | {str(Path.cwd())}
    found = set()
    for root in sorted(roots):
        try:
            result = subprocess.run(['git', '-C', root, 'worktree', 'list', '--porcelain'],
                                    capture_output=True, text=True, timeout=5,
                                    env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'})
            if result.returncode == 0:
                found.update(line[9:] for line in result.stdout.splitlines() if line.startswith('worktree '))
        except (OSError, subprocess.SubprocessError):
            continue
    return sorted(found)


def idle_worktrees(paths, cwds, now):
    result = []
    for name in paths:
        path = Path(name)
        try:
            if path.is_symlink() or not path.is_dir() or not (path / '.git').is_file():
                continue  # never label the primary checkout as a disposable worktree
            if any(c == str(path) or c.startswith(str(path) + os.sep) for c in cwds):
                continue
            age = now - max(path.stat().st_mtime, (path / '.git').stat().st_mtime)
            if age > 86400:
                result.append('idle-worktree ' + visible(path) + ' age>24h (inspect only)')
        except OSError:
            continue
    return result


def leaks():
    rows = records()
    now = time.time()
    lines = orphan_jobs()
    owners = {}
    for r in rows:
        if r['status'] != 'running':
            continue
        if now - r['heartbeat'] > LEASE_SECONDS:
            lines.append('stale ' + r['id'])
        for target in r['claims']:
            owners.setdefault(target, set()).add(r['id'])
    for target, ids in sorted(owners.items()):
        if len(ids) > 1:
            lines.append(f'double-owner {target}: ' + ','.join(sorted(ids)))
    cwds, uncertain = process_cwds()
    if uncertain:
        lines.append('worktrees: process visibility incomplete; idle detection skipped')
    else:
        lines.extend(idle_worktrees(worktrees(rows), cwds, now))
    return bounded(lines or ['leaks: none in observed scope'], 20)


def handoff_receipt(args):
    interrupted = False

    def on_interrupt(*_):
        nonlocal interrupted
        interrupted = True

    def check_interrupt():
        if interrupted:
            raise Refused('handoff interrupted')

    old_handler = signal.signal(signal.SIGINT, on_interrupt)
    try:
        receipt = handoff(args.id, args.from_owner, args.to_owner, to_kind=args.to_kind,
                          restore_status=args.restore_status, restore_heartbeat=args.restore_heartbeat,
                          check_interrupt=check_interrupt)
        print(json.dumps(receipt), flush=True)
    finally:
        signal.signal(signal.SIGINT, old_handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest='command', required=True)
    reg = commands.add_parser('register')
    reg.add_argument('--kind', choices=KINDS, required=True)
    reg.add_argument('--id', required=True)
    for name in ('repo', 'branch', 'worktree', 'task'):
        reg.add_argument('--' + name, default='')
    reg.add_argument('--owner', required=True)
    reg.add_argument('--claim', action='append', default=[])
    beat = commands.add_parser('heartbeat')
    beat.add_argument('id', nargs='?')
    beat.add_argument('--owner')
    close = commands.add_parser('close')
    close.add_argument('id')
    close.add_argument('--owner', required=True)
    transfer = commands.add_parser('handoff')
    transfer.add_argument('--id', required=True)
    transfer.add_argument('--from', dest='from_owner', required=True)
    transfer.add_argument('--to', dest='to_owner', required=True)
    transfer.add_argument('--to-kind', choices=KINDS)
    transfer.add_argument('--restore-status', choices=('running', 'closed'))
    transfer.add_argument('--restore-heartbeat', type=float)
    cl = commands.add_parser('claim')
    cl.add_argument('entity')
    cl.add_argument('--owner', help='live registered record id; defaults to the current session')
    commands.add_parser('ls').add_argument('--repo')
    commands.add_parser('leaks')
    own = commands.add_parser('owner')
    own.add_argument('word', help='слово: подстрока в заявке, task или ветке живой записи')
    own.add_argument('--repo', help='ограничить поиск одним репо')
    args = parser.parse_args(argv)
    try:
        if args.command == 'register':
            register(args.kind, args.id, args.repo, args.branch, args.worktree, args.task, args.owner, args.claim)
            print('registered ' + visible(args.id))
        elif args.command in ('heartbeat', 'close'):
            owner = args.owner if args.owner is not None else auto_owner()
            id = args.id if args.id is not None else owner
            pulse(id, owner, close=args.command == 'close')
            print(args.command + ' ' + visible(id))
        elif args.command == 'handoff':
            handoff_receipt(args)
        elif args.command == 'claim':
            owner = args.owner if args.owner is not None else auto_owner()
            print('claimed ' + visible(claim(args.entity, owner)) + ' by ' + visible(owner))
        elif args.command == 'ls':
            print(listing(args.repo))
        elif args.command == 'owner':
            text, found = owner_search(args.word, args.repo)
            print(text)
            if not found:
                print('владелец не найден: ' + visible(args.word), file=sys.stderr)
            return 0 if found else 1
        else:
            print(leaks())
        return 0
    except Refused as exc:
        print('ОТКАЗ: ' + visible(exc), file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        print('ОТКАЗ: board unavailable (no state repaired)', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
