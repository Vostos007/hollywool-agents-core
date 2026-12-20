"""Preserve legacy data and visible incomplete-thread warnings."""
import sqlite3

from tools.hh import context, store
from test_hh_context import msg


def test_existing_approval_table_is_left_untouched_and_never_used(tmp_path):
    path = tmp_path / 'db'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE approval_requests (id TEXT PRIMARY KEY, scope TEXT)')
        db.execute("INSERT INTO approval_requests VALUES ('old', 'action')")
    st = store.Store(path)
    assert st._db.execute('SELECT * FROM approval_requests').fetchall() == [('old', 'action')]
    assert not hasattr(st, 'consume_approval_request')


def test_incomplete_pagination_still_has_visible_truncation_marker():
    fetch = lambda *args: {'messages': [msg('UBOT', 'proposal', '1')], 'has_more': True}
    _, marker = context.thread_bundle(fetch, {'channel': 'C', 'thread_ts': '1', 'ts': '3'}, 'UBOT')
    assert 'truncated' in marker
