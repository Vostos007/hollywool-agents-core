#!/usr/bin/env python3
"""Serve a built decision board and keep answers in private, local SQLite state."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
from uuid import uuid4

from board_guard import built_board_problem
from orca_delivery import binding, deliver

MAX_PAGE = 16 * 1024 * 1024
MAX_BODY = 64 * 1024
ANSWER_KEY = re.compile(r'[qc][A-Za-z0-9._-]{1,63}')
REQUEST_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}')
META = 'hw:local-board'
SAVED = 'hw-local-answers'
BOOT = b'''<!doctype html><meta charset=utf-8><title>Decision board</title>
<p id="status">Opening decision board...</p><script>
(async function(){try{
 const cap=location.hash.slice(1);
 if(!/^[A-Za-z0-9_-]{43}$/.test(cap))throw Error();
 const r=await fetch('/board',{headers:{Authorization:'Bearer '+cap},redirect:'error'});
 if(!r.ok)throw Error();const html=await r.text();
 document.open();document.write(html);document.close();
}catch(e){document.getElementById('status').textContent='Use the private owner link to open this board.';}})();
</script>'''


class Refused(ValueError):
    pass


class Store:
    def __init__(self, path, *, create=False):
        path = path.absolute()
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise Refused('state path must not contain symlinks')
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        private(path, stat.S_ISDIR)
        self.path, self.db = path, path / 'decisions.db'
        if create:
            try:
                os.close(os.open(self.db, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
            except FileExistsError:
                pass
        private(self.db, stat.S_ISREG)

    @contextmanager
    def connect(self, *, write=False):
        mode = 'rw' if write else 'ro'
        with closing(sqlite3.connect(self.db.as_uri() + '?mode=' + mode, uri=True, timeout=3)) as c, c:
            c.row_factory = sqlite3.Row
            if write:
                c.execute('PRAGMA synchronous=FULL')
                c.execute('BEGIN IMMEDIATE')
            yield c

    def init(self, config, revision):
        with self.connect(write=True) as c:
            c.execute('''CREATE TABLE IF NOT EXISTS board (
                singleton INTEGER PRIMARY KEY CHECK (singleton=1), id TEXT NOT NULL,
                capability TEXT NOT NULL, binding TEXT NOT NULL, revision TEXT NOT NULL)''')
            c.execute('''CREATE TABLE IF NOT EXISTS answers (
                id TEXT PRIMARY KEY, revision TEXT NOT NULL, answers TEXT NOT NULL,
                request TEXT NOT NULL UNIQUE, recipient TEXT, owner TEXT, adoption TEXT, message_id TEXT UNIQUE)''')
            old = c.execute('SELECT binding FROM board').fetchone()
            bound = json.dumps(config, sort_keys=True)
            if old is None:
                c.execute('INSERT INTO board VALUES (1,?,?,?,?)',
                          (str(uuid4()), secrets.token_urlsafe(32), bound, revision))
            elif old['binding'] != bound:
                raise Refused('state already belongs to a different task, claim, workspace or Orca profile')
            else:
                c.execute('UPDATE board SET revision=? WHERE singleton=1', (revision,))

    def board(self):
        with self.connect() as c:
            return c.execute('SELECT id,capability,binding,revision FROM board').fetchone()

    def save(self, data):
        payload = json.dumps(data['answers'], sort_keys=True, ensure_ascii=True)
        with self.connect(write=True) as c:
            if c.execute('SELECT revision FROM board').fetchone()[0] != data['revision']:
                return False
            c.execute('INSERT OR IGNORE INTO answers (id,revision,answers,request) VALUES (?,?,?,?)',
                      (data['id'], data['revision'], payload, str(uuid4())))
            row = c.execute('SELECT revision,answers FROM answers WHERE id=?', (data['id'],)).fetchone()
            return (row['revision'], row['answers']) == (data['revision'], payload)

    def answer(self, request):
        with self.connect() as c:
            return c.execute('SELECT * FROM answers WHERE id=?', (request,)).fetchone()


def private(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Refused('state must be private and owned by this user')


def summary(row):
    return {'id': row['id'], 'state': ('stored' if row['message_id'] else
                                     'uncertain' if row['recipient'] else 'pending')}


def answer_data(data):
    if not isinstance(data, dict) or set(data) != {'board', 'revision', 'id', 'answers'}:
        return False
    request, answers = data['id'], data['answers']
    return (isinstance(request, str) and REQUEST_ID.fullmatch(request) is not None
            and isinstance(answers, dict) and 0 < len(answers) <= 256
            and all(ANSWER_KEY.fullmatch(key) and isinstance(value, str)
                    and len(value.encode('utf-8')) <= 8192 for key, value in answers.items()))


def json_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate key')
    return obj


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(4)
        super().setup()

    def log_message(self, *_):
        pass  # Never log a capability or owner content, even on a malformed request.

    def reply(self, status, body=b'', mime='application/json'):
        self.send_response(status)
        self.send_header('Content-Type', mime + '; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; img-src data:; connect-src 'self'; "
                         "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        bearer = self.headers.get_all('Authorization') or []
        return (len(bearer) == 1 and bearer[0].isascii()
                and secrets.compare_digest(bearer[0], 'Bearer ' + self.server.board['capability']))

    def do_GET(self):
        if self.headers.get_all('Host') != [self.server.host]:
            return self.reply(403)
        if self.path == '/':
            return self.reply(200, BOOT, 'text/html')
        if self.path != '/board':
            return self.reply(404)
        if not self.authorized():
            return self.reply(403)
        s = self.server
        with s.store.connect() as c:
            if c.execute('SELECT revision FROM board').fetchone()[0] != s.revision:
                return self.reply(409)
            row = c.execute('SELECT * FROM answers WHERE revision=? ORDER BY rowid DESC LIMIT 1',
                            (s.revision,)).fetchone()
        saved = json.dumps({**summary(row), 'answers': json.loads(row['answers'])} if row else {})
        suffix = (f'\n<meta name="{META}" content="{s.board["id"]}:{s.revision}">'
                  f'\n<script type="application/json" id="{SAVED}">'
                  + saved.replace('<', '\\u003c') + '</script>')
        return self.reply(200, s.page + suffix.encode(), 'text/html')

    def do_POST(self):
        s = self.server
        if (self.headers.get_all('Host') != [s.host]
                or self.headers.get_all('Origin') != ['http://' + s.host] or not self.authorized()):
            return self.reply(403)
        if self.path != '/answers':
            return self.reply(404)
        if self.headers.get_all('Content-Type') != ['application/json']:
            return self.reply(415)
        sizes = self.headers.get_all('Content-Length') or []
        if len(sizes) != 1 or not re.fullmatch(r'[0-9]{1,10}', sizes[0]) or 'Transfer-Encoding' in self.headers:
            return self.reply(400)
        count = int(sizes[0])
        if not 0 < count <= MAX_BODY:
            return self.reply(413)
        try:
            raw = self.rfile.read(count)
            data = json.loads(raw.decode('utf-8'), object_pairs_hook=json_object)
            if len(raw) != count or not answer_data(data):
                return self.reply(400)
        except (ValueError, RecursionError, TimeoutError):
            return self.reply(400)
        if (data['board'], data['revision']) != (s.board['id'], s.revision) or not s.store.save(data):
            return self.reply(409)
        row = deliver(s.store, data['id'])  # The answer and pending notification are already committed.
        result = summary(row)
        return self.reply(200 if result['state'] == 'stored' else 202, json.dumps(result).encode())


class Server(HTTPServer):
    def handle_error(self, *_):
        # Request and tool exceptions can carry owner content. The client can retry by UUID.
        print('decision-board: request failed; inspect private state before retry', file=sys.stderr)


def serve(args):
    with args.html.open('rb') as f:
        page = f.read(MAX_PAGE + 1)
    if len(page) > MAX_PAGE or built_board_problem(page):
        raise Refused('expected a bounded board built from the current template')
    body = page.split(b'</script>', 1)[-1]
    if META.encode() in body or SAVED.encode() in body:
        raise Refused('receiver-owned markers must not appear in the board body')
    with Server(('127.0.0.1', args.port), Handler) as server:
        store = Store(args.state, create=True)
        server.revision = hashlib.sha256(page).hexdigest()
        store.init(binding(args.claim, args.task, args.workspace), server.revision)
        server.store, server.board, server.page = store, store.board(), page
        server.host = f'127.0.0.1:{server.server_port}'
        # A crash while replacing the link never exposes it at default file permissions.
        with tempfile.NamedTemporaryFile(mode='w', dir=store.path, delete=False) as link:
            link.write(f'http://{server.host}/#{server.board["capability"]}\n')
        os.replace(link.name, store.path / 'owner.url')
        print('decision-board: ready; private owner.url written', flush=True)
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_subparsers(dest='command', required=True)
    for name in ('serve', 'list', 'read', 'retry'):
        mode = modes.add_parser(name, allow_abbrev=False)
        mode.add_argument('--state', type=Path, required=True)
        if name in ('read', 'retry'):
            mode.add_argument('id')
        if name == 'serve':
            mode.add_argument('--html', type=Path, required=True)
            for field in ('claim', 'task', 'workspace'):
                mode.add_argument('--' + field, required=True)
            mode.add_argument('--port', type=int, default=0)
    args = parser.parse_args()
    try:
        if args.command == 'serve':
            if not 0 <= args.port <= 65535:
                raise Refused('invalid loopback port')
            serve(args)
            return 0
        store = Store(args.state)
        if args.command == 'list':
            with store.connect() as c:
                print(json.dumps([summary(row) for row in c.execute('SELECT * FROM answers ORDER BY rowid')]))
            return 0
        if not REQUEST_ID.fullmatch(args.id) or (row := store.answer(args.id)) is None:
            raise Refused('unknown answer ID')
        if args.command == 'retry':
            result = summary(deliver(store, args.id))
        else:
            result = {**dict(row), **summary(row), 'answers': json.loads(row['answers'])}
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Refused as exc:
        print(f'decision-board: {exc}', file=sys.stderr)
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        print('decision-board: cannot use the configured private state or board', file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 2


if __name__ == '__main__':
    sys.exit(main())
