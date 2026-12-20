import pytest

from tests.test_hh_catchup import CHANNEL, NOW, FakeHistoryPoster, make_catchup, msg, ts
from tests.test_hh_listener import BOT, OWNER, ROUTES, make_listener
from tools.hh.catchup import BUDGET_S


@pytest.mark.parametrize('app,user,decision', [('ARELAY1', OWNER, 'ignored'),
                                              ('AOTHER1', OWNER, 'ignored'),
                                              ('ARELAY1', BOT, 'ignored')])
def test_connector_app_in_served_thread(tmp_path, app, user, decision):
    # PR-1a (plan A6/S9): an app/connector post in a served thread is
    # ignored before triage, thread replies and enqueue — even with a
    # stale [relay].apps entry naming it (dict-level routes bypass the
    # load-time config error on purpose to pin the admission rule itself).
    listener, store, *_ = make_listener(tmp_path, routes={**ROUTES, 'relay': {'apps': ['ARELAY1']}})
    store.remember_thread(CHANNEL, '1.0', 'general', trigger_ts='1.0')
    event = dict(type='message', channel=CHANNEL, ts='2.0', thread_ts='1.0', user=user,
                 text='question', subtype='bot_message', app_id=app)
    assert listener.handle_envelope('E1', event) == decision
    assert store.pop_batch(ROUTES['channels'][CHANNEL]) == []


def test_slow_history_leaves_time_to_file_thread_reply(tmp_path):
    now = NOW

    class SlowHistory(FakeHistoryPoster):
        def history(self, *args):
            nonlocal now
            now += BUDGET_S
            return super().history(*args)

    listener, store, *_ = make_listener(tmp_path)
    scan, _, poster, *_ = make_catchup(tmp_path, poster=SlowHistory(), handle=listener.receive,
                                        clock=lambda: now)
    parent, reply = ts(NOW - 60), ts(NOW - 10)
    store.remember_thread(CHANNEL, parent, 'general', now=NOW, trigger_ts=parent)
    poster.replies_pages[CHANNEL, parent] = [[msg(reply, thread_ts=parent)]]
    scan.run_pass()
    assert store.inbox_pending(CHANNEL, reply)
