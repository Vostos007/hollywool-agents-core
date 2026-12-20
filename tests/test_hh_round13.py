import pytest

from tests.test_hh_listener import drain, make_listener, mention_event
from tools.hh.slack_ops import SlackError


@pytest.mark.parametrize('catchup_first', [True, False])
def test_thread_mention_copies_queue_one_turn(tmp_path, catchup_first):
    eng, store, *_ = make_listener(tmp_path)
    event = mention_event(thread_ts='1.0')
    copies = [('E1', event), ('catchup:COTHER:10.0', dict(event, type='message'))]
    if catchup_first:
        copies.reverse()
    assert [eng.receive(*copy) for copy in copies] == ['inboxed', 'duplicate']
    drain(eng)
    assert [row['ts'] for row in store.pop_batch('general')] == ['10.0']


def test_first_thread_mention_queues_without_history(tmp_path):
    eng, store, poster, *_ = make_listener(tmp_path)

    def ratelimited(*args):
        raise SlackError(code='ratelimited')

    poster.replies = ratelimited
    assert eng.handle_envelope('E1', mention_event(thread_ts='1.0')) == 'queued'
    assert store.thread_trigger('COTHER', '1.0') == '10.0'
