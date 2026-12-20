import sqlite3
import threading
from types import SimpleNamespace

import pytest

from tests.test_hh_catchup import CHANNEL, NOW, make_catchup, msg, ts
from tests.test_hh_listener import FakeSocketClient, make_listener, mention_event
from tools.hh import listener


def test_legacy_reply_after_join(tmp_path):
    # Given a thread served before the upgrade
    with sqlite3.connect(tmp_path / 'state.db') as db:
        db.execute('CREATE TABLE threads(channel TEXT, thread_ts TEXT, profile TEXT, served_at REAL, PRIMARY KEY(channel, thread_ts))')
        db.execute("INSERT INTO threads VALUES ('COTHER', '1.0', 'general', 10.0)")
    eng, *_ = make_listener(tmp_path)
    # When a later reply is redelivered, then it still becomes a request
    reply = mention_event(type='message', thread_ts='1.0', ts='11.0', text='follow up')
    assert eng.handle_envelope('reply', reply) == 'queued'


def test_catchup_after_queue_commit_stop(tmp_path, monkeypatch):
    eng, st, *_ = make_listener(tmp_path)
    monkeypatch.setattr('tools.hh.store.time.time', lambda: NOW - 20)
    commit = st.enqueue_and_finish_inbox

    def stop(*args, **kwargs):
        commit(*args, **kwargs)
        raise SystemExit

    # Given a stop immediately after the admission transaction
    monkeypatch.setattr(st, 'enqueue_and_finish_inbox', stop)
    root = ts(NOW - 20)
    with pytest.raises(SystemExit):
        eng.handle_envelope('join', mention_event(channel=CHANNEL, ts=root))
    # When catch-up restarts, then the disconnected reply is recovered
    scan, _, poster, handle, _ = make_catchup(tmp_path)
    reply = ts(NOW - 10)
    poster.replies_pages[(CHANNEL, root)] = [[msg(reply, thread_ts=root)]]
    scan.run_pass()
    assert [event['ts'] for _, event in handle.calls] == [reply]


def test_ack_while_store_mutex_held(tmp_path):
    eng, st, *_ = make_listener(tmp_path)
    client = FakeSocketClient()
    envelope = SimpleNamespace(type='events_api', envelope_id='env', retry_attempt=None,
                               payload={'event_id': 'join', 'event': mention_event()})
    # Given another thread owns the store mutex when the envelope arrives
    worker = threading.Thread(target=listener.on_envelope, args=(eng, client, envelope))
    with st._lock:
        worker.start()
        worker.join(0.5)
        # Then the ack does not need the mutex to be released
        acknowledged = list(client.responses)
    worker.join()
    assert acknowledged == [{'envelope_id': 'env'}]
    assert st.inbox_count() == 1
