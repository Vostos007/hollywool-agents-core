"""Synthetic regressions for every Slack text egress and split runner paths."""
import inspect

import pytest

from tools.hh import sayd, slack_ops
from test_hh_slack_ops import FakeWeb
from test_hh_turns import event, make, toplevel


@pytest.mark.parametrize('prefix', [2989, 5988])
@pytest.mark.parametrize('mode', ['ack', 'no_ack', 'cache'])
def test_split_chunks_preserve_phone_text_at_slack_boundary(tmp_path, prefix, mode):
    """Owner decision 23.11 (second): staff see phones, even across chunks."""
    runner, store, _, claude, audit = make(tmp_path)
    web = FakeWeb()
    runner.poster = slack_ops.Slack(web)
    runner.poster.audit = audit
    source = 'x' * prefix + '912345678901'
    item = event(1, ack_ts=None if mode == 'no_ack' else '1.1')
    if mode == 'cache':
        store.cache_put('U1', 'C1', '1.0', 'вопрос 1', source, now=1000.0)
        runner.run_batch('general', [toplevel(1, ts='1.0', ack_ts=item['ack_ts'])])
        assert not claude.calls
    else:
        runner._deliver([item], {item['event_id']: source})
    texts = [kwargs['text'] for method, kwargs in web.calls if method.startswith('chat.')]
    assert len(texts) >= 2
    assert ''.join(part.removesuffix('…') for part in texts) == source


@pytest.mark.parametrize('mode', ['ack', 'no_ack', 'cache'])
def test_runner_paths_keep_staff_contacts(tmp_path, mode):
    """Owner decision 23.11 (second): staff keep phone, email and link text."""
    runner, store, _, _, audit = make(tmp_path)
    web = FakeWeb()
    runner.poster = slack_ops.Slack(web)
    runner.poster.audit = audit
    item = event(1, ack_ts=None if mode == 'no_ack' else '1.1')
    source = '+7 (900) 000-00-00 alice@example.invalid https://example.invalid/demo'
    if mode == 'cache':
        store.cache_put('U1', 'C1', '1.0', 'вопрос 1', source, now=1000.0)
        runner.run_batch('general', [toplevel(1, ts='1.0', ack_ts=item['ack_ts'])])
    else:
        runner._deliver([item], {item['event_id']: source})
    assert [kwargs['text'] for method, kwargs in web.calls if method.startswith('chat.')] == [source]
    assert source not in repr(audit.records)


def test_all_public_text_write_methods_use_guard(monkeypatch):
    public = {name: method for name, method in inspect.getmembers(slack_ops.Slack, inspect.isfunction)
              if not name.startswith('_')}
    # Every new public method must be classified, even if it uses a non-text parameter.
    assert set(public) == {'post', 'post_thread', 'update', 'replies', 'history', 'add_reaction', 'open_dm',
                           'post_proposal', 'update_proposal', 'post_ticket_notice', 'thread_has_ticket_notice',
                           'member_channels', 'has_block'}
    # member_channels: read-only ids (watch catch-up); has_block: a read-only lookup by block_id
    methods = {name: public[name] for name in ('post', 'post_thread', 'update', 'add_reaction', 'post_proposal',
                                               'update_proposal', 'post_ticket_notice')}
    seen = []
    def guard(text, *args, **kwargs):
        seen.append(text)
        return 'guarded'
    monkeypatch.setattr(slack_ops, 'guard_outgoing', guard, raising=False)
    class Web(FakeWeb):
        def reactions_add(self, **kwargs):
            self.calls.append(('reactions.add', kwargs))

        def chat_postMessage(self, **kwargs):
            self.calls.append(('chat.postMessage', kwargs))
            return {'ts': '1.0'}

        def chat_update(self, **kwargs):
            self.calls.append(('chat.update', kwargs))

    web = Web()
    poster = slack_ops.Slack(web)
    for name, method in methods.items():
        kwargs = {param: {'channel': 'C1', 'thread_ts': '1.0', 'ts': '1.1',
                          'text': 'input', 'name': 'eyes', 'marker': 'hh-notice: ticket demo',
                          'op_id': 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'}[param]
                  for param, spec in inspect.signature(method).parameters.items()
                  if param != 'self' and spec.default is inspect.Parameter.empty
                  and spec.kind not in (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)}
        getattr(poster, name)(**kwargs)
        if name == 'add_reaction':
            assert web.calls[-1][1]['name'] == 'eyes'
            kwargs['name'] = '79000000102'
            with pytest.raises(slack_ops.SlackError):
                getattr(poster, name)(**kwargs)
        elif name == 'post_ticket_notice':
            assert web.calls[-1][1]['text'] == 'guarded\nhh-notice: ticket demo'
        else:
            assert web.calls[-1][1]['text'] == 'guarded'
            assert 'input' not in str(web.calls[-1][1])
    assert seen == ['input'] * 6
    assert len(web.calls) == len(methods)
    poster.post('C1', 'input', thread_ts='1.0', block_id='hh-case-demo')
    assert web.calls[-1][1]['blocks'][0]['text']['text'] == 'guarded'  # the block repeats the guarded text
    assert 'input' not in str(web.calls[-1][1])


@pytest.mark.parametrize('name', ['79000000102', 'smile', 'eyes1', 'EYES', '', 'a' * 41, 'eyes\n'])
def test_reaction_rejected_without_sending_or_auditing_name(name, monkeypatch):
    class Audit:
        def __init__(self):
            self.records = []
        def record(self, kind, **fields):
            self.records.append((kind, fields))

    class Web(FakeWeb):
        def reactions_add(self, **kwargs):
            self.calls.append(('reactions.add', kwargs))

    audit, web = Audit(), Web()
    # Exercise the regex independently of the allowlist as well.
    if name != 'smile':
        monkeypatch.setattr(slack_ops, 'ALLOWED_REACTIONS', {'eyes', name}, raising=False)
    with pytest.raises(slack_ops.SlackError):
        slack_ops.Slack(web, audit).add_reaction('C1', '1.1', name)
    assert not web.calls
    assert audit.records == [('reaction-refused', {})]


@pytest.mark.parametrize('mode', ['post', 'runner', 'sayd'])
def test_masker_exception_posts_fixed_text(tmp_path, monkeypatch, mode):
    from test_hh_ops import FakeAudit, FakePoster, make_store

    def broken(text):
        raise RuntimeError('sensitive detail')

    monkeypatch.setattr(sayd, 'mask_cards', broken)
    source = 'карта 4111 1111 1111 1111'
    if mode == 'post':
        web = FakeWeb()
        slack_ops.Slack(web).post('C1', source)
        assert web.calls[0][1]['text'] == '[сообщение скрыто]'
    elif mode == 'runner':
        runner, _, _, _, audit = make(tmp_path)
        web = FakeWeb()
        runner.poster = slack_ops.Slack(web, audit)
        item = event(1, ack_ts=None)
        runner._deliver([item], {item['event_id']: source})
        assert web.calls[0][1]['text'] == '[сообщение скрыто]'
        assert source not in repr(audit.records)
    else:
        poster, audit = FakePoster(), FakeAudit()
        result = sayd.handle_request(make_store(tmp_path), poster, 'O', lambda p: {},
                                     {'turn_id': 'T1', 'slot': 1, 'text': source}, audit=audit)
        assert result['ok'] is True
        assert poster.posts == [('C1', '1234567890.123456', '[сообщение скрыто]')]
        assert source not in repr(audit.records)


def test_masker_exception_with_failing_audit_still_posts_fixed_text(monkeypatch):
    """Given a raising masker and a full disk under the audit, when posting,
    then the fixed text is still sent (catches the audit blocking the fallback)."""
    class DiskFullAudit:
        def record(self, *args, **kwargs):
            raise OSError(28, 'No space left on device')

    def broken(text):
        raise RuntimeError('sensitive detail')

    monkeypatch.setattr(sayd, 'mask_cards', broken)
    web = FakeWeb()
    slack_ops.Slack(web, DiskFullAudit()).post('C1', 'карта 4111 1111 1111 1111')
    assert web.calls[0][1]['text'] == '[сообщение скрыто]'


def test_style_cannot_smuggle_rich_text():
    class PermissiveWeb(FakeWeb):
        def chat_postMessage(self, **kwargs):
            self.calls.append(('chat.postMessage', kwargs))
            return {'ts': '1.0'}
    web = PermissiveWeb()
    poster = slack_ops.Slack(web)
    with pytest.raises(slack_ops.SlackError):
        poster.post('C1', 'safe', blocks=[{'text': '+7 900 000-01-02'}])
    assert not web.calls
