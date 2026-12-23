"""Orca fixtures only. No provider, daemon or credentials are used."""
import importlib
import json
from pathlib import Path
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_run
import hw_scores


@pytest.fixture
def live(monkeypatch):
    assert (Path(hw_run.__file__).parent / 'limits.py').exists(), 'live quota reader is missing'
    module = importlib.import_module('limits')
    monkeypatch.setattr(module, '_read_orca', lambda: payload())
    return module


def payload(used=98, **extra):
    now = time.time()
    provider = {'status': 'ok', 'updatedAt': now * 1000,
                'weekly': {'usedPercent': used, 'windowMinutes': 10080,
                           'resetsAt': (now + 3600) * 1000}, **extra}
    return {'ok': True, 'result': {'rateLimits': {'codex': provider, 'cursor': {
        'status': 'ok', 'updatedAt': now * 1000,
        'monthly': {'usedPercent': 30, 'resetsAt': (now + 7200) * 1000}}},
        'email': 'private@example.test', 'token': 'sk-do-not-echo'}}


def test_snapshot_redacts_and_caches(live, tmp_path, monkeypatch):
    monkeypatch.setenv('HW_RUN_LIMITS_CACHE', str(tmp_path / 'cache' / 'limits.json'))
    first = live.snapshot()
    assert first['available']
    assert live.assess('codex', first)['limited']
    assert live.assess('cursor', first)['remaining'] == 70
    monkeypatch.setattr(live, '_read_orca', lambda: pytest.fail('cache not used'))
    assert live.snapshot() == first
    text = json.dumps(first) + (tmp_path / 'cache' / 'limits.json').read_text()
    assert 'private@' not in text and 'sk-do-not-echo' not in text


def test_readonly_and_unavailable(live, tmp_path, monkeypatch):
    target = tmp_path / 'missing' / 'limits.json'
    monkeypatch.setenv('HW_RUN_LIMITS_CACHE', str(target))
    assert live.snapshot(cache=False)['available']
    assert not target.exists()
    monkeypatch.setattr(live, '_read_orca', lambda: (_ for _ in ()).throw(OSError('secret')))
    snap = live.snapshot(cache=False)
    assert not snap['available']
    assert not live.assess('codex', snap)['limited']
    assert 'secret' not in json.dumps(snap)


def test_stale_and_expired_are_unknown(live):
    data = payload()
    data['result']['rateLimits']['codex']['updatedAt'] = (time.time() - 86400) * 1000
    assert live.assess('codex', live.normalize(data))['remaining'] is None
    data = payload()
    data['result']['rateLimits']['codex']['weekly']['resetsAt'] = 1000
    assert not live.assess('codex', live.normalize(data))['limited']


def test_monthly_bucket_and_inactive_account(live):
    data = payload(20)
    state = data['result']['rateLimits']
    state['cursor']['buckets'] = [{'name': 'private@example.test', 'usedPercent': 100,
                                   'resetsAt': (time.time() + 4000) * 1000}]
    state['inactiveCodexAccounts'] = [{'accountId': 'private@example.test',
                                      'rateLimits': state['codex']}]
    state['codex']['weekly']['usedPercent'] = 99
    snap = live.normalize(data)
    assert live.assess('cursor', snap)['limited']
    assert live.assess('codex', snap)['limited']
    assert len([r for r in snap['accounts'] if r['provider'] == 'codex']) == 2
    assert 'private@' not in json.dumps(snap)


def test_explicit_agent_refused_with_reset_and_hint(live, monkeypatch):
    snap = live.normalize(payload())
    monkeypatch.setattr(live, 'snapshot', lambda **kw: snap)
    with pytest.raises(hw_run.HwRunError, match='лимит codex') as err:
        hw_run._task_plan('terra-oc', None, None, 'code', 'implementation', False)
    assert live.assess('codex', snap)['resets_at'] in str(err.value)
    assert 'замена: ' in str(err.value)


def _refusal(live, monkeypatch, data, agent='terra-oc'):
    """Отказ по живой квоте из _task_plan на выдуманном снимке."""
    snap = live.normalize(data)
    monkeypatch.setattr(live, 'snapshot', lambda **kw: snap)
    with pytest.raises(hw_run.QuotaRefused) as err:
        hw_run._task_plan(agent, None, None, 'code', 'implementation', False)
    return err.value, snap


def test_quota_refused_reserve_names_window_reserve_and_replacement(live, monkeypatch):
    exc, snap = _refusal(live, monkeypatch, payload(96))
    p = exc.payload
    assert (p['status'], p['reason'], p['provider'], p['cause']) == ('refused', 'limit', 'codex', 'reserve')
    assert p['reserve_percent'] == 5
    assert p['windows'] == live.assess('codex', snap)['windows']
    assert p['windows'][0] == {'window': 'weekly', 'remaining': 4,
                               'resets_at': live.assess('codex', snap)['resets_at'], 'exhausted': False}
    assert 'лимит codex: окно weekly — осталось 4.0 %, запас 5 % (не исчерпан, придержан)' in str(exc)
    assert f"сброс {p['resets_at']}" in str(exc)
    assert f"замена: {p['hint']}" in str(exc)


def test_quota_refused_exhausted_names_the_exhausted_window(live, monkeypatch):
    exc, _ = _refusal(live, monkeypatch, payload(100))
    p = exc.payload
    assert p['cause'] == 'exhausted'
    assert [w['exhausted'] for w in p['windows']] == [True]
    assert 'лимит codex: окно weekly исчерпано' in str(exc)
    assert 'запас' not in str(exc)
    assert f"сброс {p['resets_at']}" in str(exc) and f"замена: {p['hint']}" in str(exc)


def test_quota_refused_provider_flag_says_no_window(live, monkeypatch):
    raw = _cursor(37, 20)
    raw['result']['rateLimits']['cursor'].update(status='limited', limited=True)
    exc, _ = _refusal(live, monkeypatch, raw, agent='composer-cursor')
    p = exc.payload
    assert p['provider'] == 'cursor-models' and p['cause'] == 'provider_flag'
    assert p['windows'] == [] and p['resets_at'] is None
    assert 'провайдер сообщил о лимите, окно не названо' in str(exc)
    assert 'сброс неизвестен' in str(exc)


def test_quota_refused_unknown_quota_key_names_the_roster_key(live):
    exc = hw_run.QuotaRefused('cursor-typo', live.assess('cursor-typo', live.normalize(payload(30))), 'x-agent')
    p = exc.payload
    assert p['cause'] == 'unknown_quota_key' and p['windows'] == []
    assert p['resets_at'] is None and p['hint'] == 'x-agent'
    assert 'такого ключа квоты нет в списке' in p['message'] and 'roster.yaml' in p['message']
    assert 'замена' not in p['message']


def test_unavailable_keeps_plan_and_low_warns(live, monkeypatch, capsys):
    monkeypatch.setattr(live, 'snapshot', lambda **kw: {'available': False, 'accounts': []})
    plan = hw_run._task_plan('terra-oc', None, None, 'code', 'implementation', False)
    assert plan['agent'] == 'terra-oc'
    assert 'limits: unavailable' in plan['warnings']
    monkeypatch.setattr(live, 'snapshot', lambda **kw: live.normalize(payload(85)))
    plan = hw_run._task_plan('terra-oc', None, None, 'code', 'implementation', False)
    assert any('15%' in w for w in plan['warnings'])


def test_ladder_skips_exhausted_provider(live, monkeypatch, capsys):
    monkeypatch.setattr(live, 'snapshot', lambda **kw: live.normalize(payload()))
    entries = [{'id': 'blocked', 'can': ['worker'], 'priority': {'worker': 1},
                'hw_run': {'quota': 'codex', 'models': {'m': {}}}},
               {'id': 'free', 'can': ['worker'], 'priority': {'worker': 2},
                'hw_run': {'quota': 'none', 'models': {'m': {}}}}]
    assert hw_scores.pick_agent_and_effort(entries, 'm', 'code') == ('free', None)
    assert capsys.readouterr().err.count('skip blocked: limit codex until') == 1


@pytest.mark.parametrize('agent', ['terra-pi', 'sol-pi', 'astra-pi'])  # luna-pi: paid refusal first
def test_pi_openai_codex_is_not_held_by_the_codex_cli_account(live, monkeypatch, agent):
    # Owner 13.11.2026: pi openai-codex and the codex program are two subscriptions on
    # different accounts; Orca's codex row is the codex program's account.
    monkeypatch.setattr(live, 'snapshot', lambda **kw: live.normalize(payload()))
    assert live.reason('codex', live.snapshot()) is not None  # the codex account is exhausted
    plan = hw_run._task_plan(agent, None, None, 'code', 'implementation', False)
    assert plan['agent'] == agent and plan['quota'] == 'codex-pi'


def test_every_pi_openai_codex_route_has_its_own_quota():
    import yaml
    roster = yaml.safe_load((Path(hw_run.__file__).resolve().parents[2] / 'roster.yaml').read_text())
    routes = [e for e in roster['models'] if (e.get('hw_run') or {}).get('cli') == 'pi'
              and e['hw_run'].get('provider') == 'openai-codex']
    assert {e['id'] for e in routes} >= {'luna-pi', 'terra-pi', 'sol-pi', 'astra-pi'}
    assert all(e['hw_run'].get('quota') == 'codex-pi' for e in routes)


def test_untracked_codex_pi_shows_unknown_not_unmetered(live):
    data = live.normalize(payload())
    entries = [{'id': 'sol-pi', 'hw_run': {'quota': 'codex-pi'}},
               {'id': 'ds-flash-free-oc', 'hw_run': {'quota': 'none'}}]
    out = live.render(data, entries)
    assert 'sol-pi | codex-pi | unknown | -' in out
    assert 'ds-flash-free-oc | none | unmetered | -' in out
    assert live.reason('codex-pi', data) is None
    assert not live.mark_result({'reason': 'limit'}, 'sol-pi', 'codex-pi', data, '/nonexistent')


def _antigravity(used):
    data = payload()
    now = time.time()
    data['result']['rateLimits']['antigravity'] = {
        'status': 'ok', 'updatedAt': now * 1000,
        'weekly': {'usedPercent': used, 'windowMinutes': 10080, 'resetsAt': (now + 3600) * 1000}}
    return data


def _gemini(used):
    """Аккаунт pi google-ai-ultra: в снимке Orca это провайдер gemini, отдельное ведро
    (16.12.2026), не antigravity."""
    data = payload()
    now = time.time()
    data['result']['rateLimits']['gemini'] = {
        'status': 'ok', 'updatedAt': now * 1000,
        'weekly': {'usedPercent': used, 'windowMinutes': 10080, 'resetsAt': (now + 3600) * 1000}}
    return data


@pytest.mark.parametrize('agent', ['hydrogen-agy', 'orch-argon-agy'])
def test_new_agy_routes_share_the_antigravity_limit(live, monkeypatch, agent):
    monkeypatch.setattr(live, 'snapshot', lambda **kw: live.normalize(_antigravity(99)))
    with pytest.raises(hw_run.HwRunError, match='лимит antigravity'):
        hw_run._task_plan(agent, None, None, 'code', 'implementation', False)
    monkeypatch.setattr(live, 'snapshot', lambda **kw: live.normalize(_antigravity(10)))
    assert hw_run._task_plan(agent, None, None, 'code', 'implementation', False)['quota'] == 'antigravity-gemini'


def test_ladder_skips_hydrogen_when_antigravity_is_exhausted(live, monkeypatch, capsys):
    import yaml
    monkeypatch.setattr(live, 'snapshot', lambda **kw: live.normalize(_antigravity(99)))
    roster = Path(hw_run.__file__).resolve().parents[2] / 'roster.yaml'
    entries = hw_scores._expand_roster(yaml.safe_load(roster.read_text()))['models']
    # 16.12: подмога при лимите agy — pi-маршрут hydrogen на ДРУГОМ ведре (gemini) остаётся;
    # обе записи носят модель, но агр запускает только hydrogen-agy
    assert hw_scores.pick_agent_and_effort(entries, 'gemini-4-hydrogen', 'check') == ('hydrogen-pi', 'low')
    assert 'skip hydrogen-agy: limit antigravity-gemini until' in capsys.readouterr().err
    # исчерпаны оба ведра — кандидата нет
    raw = _antigravity(99)
    raw['result']['rateLimits']['gemini'] = _gemini(99)['result']['rateLimits']['gemini']
    monkeypatch.setattr(live, 'snapshot', lambda **kw: live.normalize(raw))
    assert hw_scores.pick_agent_and_effort(entries, 'gemini-4-hydrogen', 'check') == (None, None)


def _mark_spy(monkeypatch):
    """Подставной model_limits.mark: собирает моменты отметок, ничего не пишет."""
    sys.path.insert(0, str(Path(hw_run.__file__).resolve().parents[2]))
    from orchestration import model_limits
    seen = []
    monkeypatch.setattr(model_limits, 'mark', lambda home, agent, until: seen.append(until))
    return seen


def test_limit_result_marks_exact_reset(live, monkeypatch, tmp_path):
    seen = _mark_spy(monkeypatch)
    snap = live.normalize(payload(100)) # исчерпано: 100 %, не порог выбора 95 %
    assert live.mark_result({'reason': 'limit'}, 'terra-pi', 'codex', snap, tmp_path)
    assert seen == [live.assess('codex', snap)['resets_at']]
    assert not live.mark_result({'reason': 'failed'}, 'terra-pi', 'codex', snap, tmp_path)


def test_assert_error_text_and_unexhausted_snapshot_no_mark(live, monkeypatch, tmp_path):
    """Решение владельца 09.11: «weekly usage limit reached» внутри AssertionError —
    не признак лимита; снимок без исчерпанных окон отметки не даёт."""
    seen = _mark_spy(monkeypatch)
    snap = live.normalize(payload(30))
    verdict = hw_run.classify('pi', 1, '', 'AssertionError: weekly usage limit reached', None)
    assert verdict['reason'] != 'limit'
    assert not live.mark_result(verdict, 'terra-pi', 'codex', snap, tmp_path)
    assert seen == []


def test_real_limit_error_marks_exhausted_session_reset(live, monkeypatch, tmp_path):
    """Настоящая ошибка лимита + в свежем снимке session 100 % со сбросом через 3 ч —
    отметка до сброса этого окна из снимка."""
    seen = _mark_spy(monkeypatch)
    raw = payload(30, session={'usedPercent': 100, 'resetsAt': (time.time() + 3 * 3600) * 1000})
    snap = live.normalize(raw)
    verdict = hw_run.classify('pi', 1, '', "429 you've hit your 5-hour usage limit", None)
    assert verdict['reason'] == 'limit'
    assert live.mark_result(verdict, 'terra-pi', 'codex', snap, tmp_path)
    session = next(w for w in snap['accounts'][0]['windows'] if w['window'] == 'session')
    assert seen == [session['resets_at']]


def test_exhausted_weekly_extends_mark_to_weekly_reset(live, monkeypatch, tmp_path):
    """Исчерпаны и session, и weekly — отметка до более позднего недельного сброса,
    а не до сброса окна, названного в тексте ошибки."""
    seen = _mark_spy(monkeypatch)
    raw = payload(100, session={'usedPercent': 100, 'resetsAt': (time.time() + 3 * 3600) * 1000})
    raw['result']['rateLimits']['codex']['weekly']['resetsAt'] = (time.time() + 100 * 3600) * 1000
    snap = live.normalize(raw)
    verdict = hw_run.classify('pi', 1, '', "429 you've hit your 5-hour usage limit", None)
    assert live.mark_result(verdict, 'terra-pi', 'codex', snap, tmp_path)
    weekly = next(w for w in snap['accounts'][0]['windows'] if w['window'] == 'weekly')
    assert seen == [weekly['resets_at']]


def test_limit_error_without_orca_no_mark(live, monkeypatch, tmp_path):
    """Orca недоступен — отметки нет и исключения наружу нет."""
    seen = _mark_spy(monkeypatch)
    monkeypatch.setattr(live, '_read_orca', lambda: (_ for _ in ()).throw(OSError('down')))
    snap = live.snapshot(cache=False)
    assert not snap['available']
    verdict = hw_run.classify('pi', 1, '', "429 you've hit your 5-hour usage limit", None)
    assert live.mark_result(verdict, 'terra-pi', 'codex', snap, tmp_path) is False
    assert seen == []


def test_stale_snapshot_no_mark(live, monkeypatch, tmp_path):
    """Снимок старше порога свежести — отметки нет, даже если окно в нём исчерпано."""
    import datetime
    seen = _mark_spy(monkeypatch)
    raw = payload(30, session={'usedPercent': 100, 'resetsAt': (time.time() + 3 * 3600) * 1000})
    snap = live.normalize(raw)
    snap['accounts'][0]['updated_at'] = datetime.datetime.fromtimestamp(
        time.time() - 16 * 60, datetime.timezone.utc).isoformat()
    verdict = hw_run.classify('pi', 1, '', "429 you've hit your 5-hour usage limit", None)
    assert not live.mark_result(verdict, 'terra-pi', 'codex', snap, tmp_path)
    assert seen == []


def test_session_ninety_percent_no_mark(live, monkeypatch, tmp_path):
    """Снимок session 90 %: окно не исчерпано — отметки нет, каким бы ни был текст."""
    seen = _mark_spy(monkeypatch)
    raw = payload(30, session={'usedPercent': 90, 'resetsAt': (time.time() + 500) * 1000})
    snap = live.normalize(raw)
    verdict = hw_run.classify('pi', 1, '', "429 you've hit your 5-hour usage limit", None)
    assert verdict['reason'] == 'limit'
    assert not live.mark_result(verdict, 'terra-pi', 'codex', snap, tmp_path)
    assert seen == []


@pytest.mark.parametrize('used', [96, 99])
def test_session_near_limit_no_mark(live, monkeypatch, tmp_path, used):
    """Расход 96–99 % без признака limited от Orca: окно не исчерпано — отметки нет
    (порог выбора 95 % не основание выключать исполнителя до сброса)."""
    seen = _mark_spy(monkeypatch)
    raw = payload(30, session={'usedPercent': used, 'resetsAt': (time.time() + 500) * 1000})
    snap = live.normalize(raw)
    verdict = hw_run.classify('pi', 1, '', "429 you've hit your 5-hour usage limit", None)
    assert verdict['reason'] == 'limit'
    assert not live.mark_result(verdict, 'terra-pi', 'codex', snap, tmp_path)
    assert seen == []


def test_cache_round_trip_keeps_near_limit_unexhausted(live, monkeypatch, tmp_path):
    """96 % через кэш снимка: порог выбора 95 % не превращается в признак Orca
    «исчерпано» при повторном разборе кэша — отметки нет; 100 % — отметка есть."""
    monkeypatch.setenv('HW_RUN_LIMITS_CACHE', str(tmp_path / 'cache' / 'limits.json'))
    seen = _mark_spy(monkeypatch)
    reset = (time.time() + 3 * 3600) * 1000
    monkeypatch.setattr(live, '_read_orca', lambda: payload(30, session={'usedPercent': 96, 'resetsAt': reset}))
    live.snapshot()
    monkeypatch.setattr(live, '_read_orca', lambda: pytest.fail('cache not used'))
    cached = live.snapshot()
    windows = {w['window']: w for w in cached['accounts'][0]['windows']}
    assert windows['session']['limited'] and not windows['session']['exhausted']
    verdict = hw_run.classify('pi', 1, '', "429 you've hit your 5-hour usage limit", None)
    assert not live.mark_result(verdict, 'terra-pi', 'codex', cached, tmp_path)
    assert seen == []
    (tmp_path / 'cache' / 'limits.json').unlink()
    monkeypatch.setattr(live, '_read_orca', lambda: payload(30, session={'usedPercent': 100, 'resetsAt': reset}))
    live.snapshot()
    monkeypatch.setattr(live, '_read_orca', lambda: pytest.fail('cache not used'))
    assert live.mark_result(verdict, 'terra-pi', 'codex', live.snapshot(), tmp_path)
    assert len(seen) == 1


def test_pytest_line_with_word_limit_is_not_a_limit():
    line = ('FAILED tools/hw-run/tests/test_hw_run_limits.py::test_usage_limit_window - assert 3 == 2\n'
            '1 failed in 0.01s')
    verdict = hw_run.classify('pi', 1, '', line, None)
    assert verdict['reason'] != 'limit'


@pytest.mark.parametrize('text', [
    'INFO weekly usage limit configured to 1000 requests',
    'INFO retry policy: try again at 10:00',
])
def test_journal_lines_without_limit_marker_are_not_a_limit(text):
    """Журнал настройки без признака лимита — не ошибка лимита; строка с признаком
    (например quota) может выглядеть как лимит, но отметку решает снимок Orca."""
    verdict = hw_run.classify('pi', 1, '', text, None)
    assert verdict['reason'] != 'limit'


def test_journal_line_does_not_mark_any_window(live, monkeypatch, tmp_path):
    """INFO о настройке недельного лимита не ставит автоотметку до сброса окна."""
    seen = _mark_spy(monkeypatch)
    snap = live.normalize(payload())
    verdict = hw_run.classify('pi', 1, '', 'INFO weekly usage limit configured to 1000 requests', None)
    assert verdict['reason'] != 'limit'
    assert not live.mark_result(verdict, 'terra-pi', 'codex', snap, tmp_path)
    assert seen == []


def test_generic_limit_does_not_guess_window(live, monkeypatch, tmp_path):
    seen = _mark_spy(monkeypatch)
    snap = live.normalize(payload(20, session={'usedPercent': 90, 'resetsAt': (time.time() + 500) * 1000}))
    assert not live.mark_result({'reason': 'limit'}, 'terra-pi', 'codex', snap, tmp_path)
    assert seen == []


def test_expired_limited_flag_is_not_a_new_block(live, monkeypatch):
    raw = payload(99, status='limited', limited=True)
    raw['result']['rateLimits']['codex']['weekly']['resetsAt'] = (time.time() - 1) * 1000
    snap = live.normalize(raw)
    assert not live.assess('codex', snap)['limited']
    raw = payload(99, status='limited')
    snap = live.normalize(raw)
    reset = max(w['resets_at'] for w in snap['accounts'][0]['windows'])
    import datetime
    monkeypatch.setattr(live.time, 'time', lambda: datetime.datetime.fromisoformat(reset).timestamp() + 1)
    assert not live.assess('codex', snap)['limited']


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -1, 101, True, '98'])
def test_invalid_usage_is_unknown(live, value):
    assert live.assess('codex', live.normalize(payload(value)))['remaining'] is None


def test_limits_cli_bounded_and_safe(live, monkeypatch, capsys):
    monkeypatch.setattr(live, 'snapshot', lambda **kw: live.normalize(payload()))
    # Этот тест проверяет снимок, не датированные блоки или задания с хоста.
    monkeypatch.setattr(hw_run.hw_limits, 'active', lambda: {})
    monkeypatch.setattr(live, 'running_jobs', lambda *args, **kw: [])
    assert hw_run.main(['limits']) == 0
    out = capsys.readouterr().out
    # 21: 19 (Cursor's three rows 15.11 plus the second Antigravity scope row and its
    # estimate) + строка pi-маршрутов Gemini (google-ai-ultra, 16.12) с её оценкой.
    # 22: строка расхода платного API hermes (#1124).
    assert len(out.splitlines()) <= 22 and 'codex' in out
    assert 'private@' not in out and 'sk-do-not-echo' not in out
    assert hw_run.main(['limits', '--json']) == 0
    out = capsys.readouterr().out
    assert json.loads(out)['snapshot']['available']
    assert 'private@' not in out


# Owner 15.11.2026: Cursor «Cursor Models» (Composer, Grok) and «Other Models»
# (Claude, Gemini, GPT through Cursor) run out separately; auto is not stopped.
def _cursor(models, other, names=('Cursor Models', 'Other Models')):
    data = payload(20)
    now = time.time()
    data['result']['rateLimits']['cursor'] = {
        'status': 'ok', 'updatedAt': now * 1000,
        'monthly': {'usedPercent': 40, 'windowMinutes': 44640, 'resetsAt': (now + 86400) * 1000},
        'buckets': [{'name': names[0], 'usedPercent': models, 'windowMinutes': 44640,
                     'resetsAt': (now + 86400) * 1000},
                    {'name': names[1], 'usedPercent': other, 'windowMinutes': 44640,
                     'resetsAt': (now + 86400) * 1000}]}
    return data


def test_cursor_other_models_exhausted_does_not_stop_composer_and_grok(live):
    snap = live.normalize(_cursor(37, 100))
    assert not live.assess('cursor-models', snap)['limited']
    assert live.assess('cursor-models', snap)['remaining'] == 60  # общий месячный 40 % тоже учтён
    assert live.reason('cursor-other', snap).startswith('limit cursor-other until')
    assert live.assess('cursor', snap)['limited']  # голый ключ провайдера по-прежнему строгий
    assert not live.assess('cursor-auto', snap)['limited']
    text = json.dumps(snap)
    assert 'Other Models' not in text and 'Cursor Models' not in text  # метки Orca не хранятся


def test_cursor_models_exhausted_stops_composer_not_other(live):
    snap = live.normalize(_cursor(100, 10))
    assert live.assess('cursor-models', snap)['limited']
    assert not live.assess('cursor-other', snap)['limited']


def test_cursor_unknown_bucket_name_still_stops_every_cursor_route(live):
    snap = live.normalize(_cursor(10, 100, names=('Cursor Models', 'private@example.test')))
    assert live.assess('cursor-models', snap)['limited']
    assert live.assess('cursor-other', snap)['limited']
    assert not live.assess('cursor-auto', snap)['limited']
    assert 'private@' not in json.dumps(snap)


def test_cursor_buckets_survive_the_cache(live, tmp_path, monkeypatch):
    monkeypatch.setenv('HW_RUN_LIMITS_CACHE', str(tmp_path / 'cache' / 'limits.json'))
    monkeypatch.setattr(live, '_read_orca', lambda: _cursor(37, 100))
    first = live.snapshot()
    monkeypatch.setattr(live, '_read_orca', lambda: pytest.fail('cache not used'))
    cached = live.snapshot()
    assert cached == first
    assert not live.assess('cursor-models', cached)['limited']
    assert live.assess('cursor-other', cached)['limited']


def test_cursor_cache_with_forged_scope_is_refused(live, tmp_path, monkeypatch):
    path = tmp_path / 'cache' / 'limits.json'
    monkeypatch.setenv('HW_RUN_LIMITS_CACHE', str(path))
    monkeypatch.setattr(live, '_read_orca', lambda: _cursor(37, 100))
    live.snapshot()
    data = json.loads(path.read_text())
    for row in data['accounts']:
        for w in row['windows']:
            if w.get('scope') == 'other':
                w['scope'] = 'everything'
    path.write_text(json.dumps(data))
    assert live._cached(path, time.time()) is None


def test_cursor_mark_follows_the_bucket(live, monkeypatch, tmp_path):
    seen = _mark_spy(monkeypatch)
    snap = live.normalize(_cursor(37, 100))
    assert not live.mark_result({'reason': 'limit'}, 'composer-cursor', 'cursor-models', snap, tmp_path)
    assert not live.mark_result({'reason': 'limit'}, 'auto-cursor', 'cursor-auto', snap, tmp_path)
    assert seen == []
    assert live.mark_result({'reason': 'limit'}, 'opus-cursor', 'cursor-other', snap, tmp_path)
    assert seen == [live.assess('cursor-other', snap)['resets_at']]


def test_unknown_quota_key_is_closed_not_open(live):
    snap = live.normalize(_cursor(0, 0))
    assert live.assess('cursor-typo', snap)['limited']
    assert live.assess(None, snap)['limited'] is False


def test_assess_reserve_cause_and_closing_windows(live):
    snap = live.normalize(payload(96))  # 96 %: порог выбора сработал, окно не исчерпано
    state = live.assess('codex', snap)
    assert state['limited'] and state['cause'] == 'reserve'
    assert [w['window'] for w in state['windows']] == ['weekly']
    assert state['windows'][0]['exhausted'] is False
    assert state['windows'][0]['remaining'] == 4
    assert state['windows'][0]['resets_at'] == state['resets_at']


def test_assess_exhausted_cause_lists_every_closing_window(live):
    raw = payload(97, session={'usedPercent': 100, 'resetsAt': (time.time() + 2 * 3600) * 1000})
    state = live.assess('codex', live.normalize(raw))
    assert state['cause'] == 'exhausted'
    assert [w['window'] for w in state['windows']] == ['session', 'weekly']
    assert [w['exhausted'] for w in state['windows']] == [True, False]


def test_assess_provider_flag_cause_without_windows(live):
    raw = _cursor(37, 20)
    raw['result']['rateLimits']['cursor'].update(status='limited', limited=True)
    snap = live.normalize(raw)
    for key in ('cursor', 'cursor-models', 'cursor-other'):
        state = live.assess(key, snap)
        assert state['limited'] and state['cause'] == 'provider_flag' and state['windows'] == []


def test_assess_unknown_quota_key_cause(live):
    state = live.assess('cursor-typo', live.normalize(_cursor(0, 0)))
    assert state['limited'] and state['cause'] == 'unknown_quota_key' and state['windows'] == []


def test_assess_not_limited_has_no_cause_and_keeps_old_keys(live):
    state = live.assess('codex', live.normalize(payload(30)))
    assert not state['limited'] and state['cause'] is None and state['windows'] == []
    assert set(state) == {'limited', 'remaining', 'resets_at', 'cause', 'windows'}
    assert state['remaining'] == 70 and state['resets_at']


def test_assess_expired_window_is_not_a_closing_window(live):
    raw = payload(99)
    raw['result']['rateLimits']['codex']['weekly']['resetsAt'] = 1000  # истёкшее окно — неизвестность
    state = live.assess('codex', live.normalize(raw))
    assert not state['limited'] and state['cause'] is None and state['windows'] == []


@pytest.mark.parametrize('used,limited,cause', [(20, False, None), (95, False, None),
                                              (95.1, True, 'reserve'), (100, True, 'exhausted')])
def test_assess_preserves_legacy_values_at_reserve_boundary(live, used, limited, cause):
    snap = live.normalize(payload(used))
    reset = snap['accounts'][0]['windows'][0]['resets_at']
    state = live.assess('codex', snap)
    assert {key: state[key] for key in ('limited', 'remaining', 'resets_at')} == {
        'limited': limited, 'remaining': 100 - used, 'resets_at': reset}
    assert state['cause'] == cause


def test_quota_refused_lists_all_closing_windows(live, monkeypatch):
    raw = payload(97, session={'usedPercent': 100, 'resetsAt': (time.time() + 7200) * 1000})
    exc, snap = _refusal(live, monkeypatch, raw)
    state = live.assess('codex', snap)
    assert exc.payload['windows'] == state['windows']
    assert exc.payload['cause'] == 'exhausted'
    assert 'окно session исчерпано' in exc.payload['message']
    assert 'окно weekly — осталось 3.0 %' in exc.payload['message']
    assert '\n' not in exc.payload['message']


def test_quota_refused_caps_and_prioritizes_windows(live):
    buckets = [{'usedPercent': 96}, *({'usedPercent': 98} for _ in range(7)),
               {'usedPercent': 97, 'limited': True}]
    state = live.assess('codex', live.normalize(payload(99, buckets=buckets)))
    expected = ['bucket-9', 'weekly', *[f'bucket-{n}' for n in range(2, 8)]]
    for windows in (state['windows'], state['windows'][::-1]):
        receipt = hw_run.QuotaRefused('codex', {**state, 'windows': windows}, 'other').payload
        assert [w['window'] for w in receipt['windows']] == expected
        assert receipt['windows_total'] == len(windows) == 10
        assert 'и ещё 2; сброс' in receipt['message'] and 'окно bucket-8 ' not in receipt['message']


@pytest.mark.parametrize('remaining,shown', [(4.99, '4.9'), (0.04, '0.0')])
def test_quota_refused_floors_remaining(live, monkeypatch, remaining, shown):
    exc, _ = _refusal(live, monkeypatch, payload(100 - remaining))
    assert f'осталось {shown} %, запас 5 %' in exc.payload['message']


def test_roster_cursor_routes_use_their_bucket():
    import yaml
    roster = yaml.safe_load((Path(hw_run.__file__).resolve().parents[2] / 'roster.yaml').read_text())
    quota = {e['id']: (e.get('hw_run') or {}).get('quota') for e in roster['models']}
    assert {a: quota[a] for a in ('composer-cursor', 'grok-cursor', 'opus-cursor', 'sonnet-cursor',
                                  'haiku-cursor', 'auto-cursor')} == {
        'composer-cursor': 'cursor-models', 'grok-cursor': 'cursor-models',
        'opus-cursor': 'cursor-other', 'sonnet-cursor': 'cursor-other', 'haiku-cursor': 'cursor-other',
        'auto-cursor': 'cursor-auto'}
    import limits
    assert all(q is None or q in limits.QUOTA_KEYS for q in quota.values())


def test_cursor_render_shows_buckets_without_a_bare_cursor_row(live):
    snap = live.normalize(_cursor(37, 100))
    entries = [{'id': 'composer-cursor', 'hw_run': {'quota': 'cursor-models'}},
               {'id': 'opus-cursor', 'hw_run': {'quota': 'cursor-other'}},
               {'id': 'auto-cursor', 'hw_run': {'quota': 'cursor-auto'}}]
    out = live.render(snap, entries)
    assert 'composer-cursor | cursor-models | 60%' in out
    assert '! opus-cursor | cursor-other | 0%' in out
    assert 'auto-cursor | cursor-auto | unmetered | -' in out
    assert '| cursor |' not in out


def test_check_ladder_reaches_grok_when_other_models_are_exhausted(live, monkeypatch, capsys):
    monkeypatch.setattr(live, 'snapshot', lambda **kw: live.normalize(_cursor(37, 100)))
    entries = [{'id': 'haiku-cursor', 'can': ['reviewer'], 'priority': {'reviewer': 1},
                'hw_run': {'quota': 'cursor-other', 'models': {'m': {}}}},
               {'id': 'grok-cursor', 'can': ['reviewer'], 'priority': {'reviewer': 2},
                'hw_run': {'quota': 'cursor-models', 'models': {'m': {}}}}]
    assert hw_scores.pick_agent_and_effort(entries, 'm', 'check') == ('grok-cursor', None)
    assert 'skip haiku-cursor: limit cursor-other until' in capsys.readouterr().err


def test_cursor_provider_wide_limited_flag_still_stops_buckets(live):
    # Codex review 15.11: Orca's provider flag with no exhausted bucket stops every route.
    raw = _cursor(37, 20)
    raw['result']['rateLimits']['cursor'].update(status='limited', limited=True)
    snap = live.normalize(raw)
    assert live.assess('cursor-models', snap)['limited']
    assert live.assess('cursor-other', snap)['limited']
    # The same flag explained by an exhausted Other Models bucket does not stop Composer.
    raw = _cursor(37, 100)
    raw['result']['rateLimits']['cursor'].update(status='limited', limited=True)
    snap = live.normalize(raw)
    assert not live.assess('cursor-models', snap)['limited']
    assert live.assess('cursor-other', snap)['limited']


# Owner 04.12.2026: Antigravity session/weekly are the max of the per-kind buckets.
# A scoped route follows its own buckets. Numbers below are the measured snapshot.
def _agy(*, gemini_weekly=61, claude_weekly=96, session=3, weekly=96, buckets=True,
         extra_name=None, extra_used=100, extra_reset=None, limited=False, fresh_five_hour=False):
    data = payload(20)
    now = time.time()
    reset = (now + 3600) * 1000
    raw = {
        'status': 'limited' if limited else 'ok', 'updatedAt': now * 1000,
        'session': {'usedPercent': session, 'windowMinutes': 300, 'resetsAt': reset},
        'weekly': {'usedPercent': weekly, 'windowMinutes': 10080, 'resetsAt': reset}}
    if limited:
        raw['limited'] = True
    if buckets:
        raw['buckets'] = [
            {'name': 'Gemini Models · Weekly', 'usedPercent': gemini_weekly,
             'windowMinutes': 10080, 'resetsAt': reset},
            {'name': 'Gemini Models · Five Hour', 'usedPercent': 3,
             'windowMinutes': 300, 'resetsAt': reset},
            {'name': 'Claude and GPT models · Weekly', 'usedPercent': claude_weekly,
             'windowMinutes': 10080, 'resetsAt': reset},
            {'name': 'Claude and GPT models · Five Hour', 'usedPercent': 0,
             'windowMinutes': 300, 'resetsAt': reset if fresh_five_hour else 0}]
        if extra_name:
            raw['buckets'].append({'name': extra_name, 'usedPercent': extra_used,
                                   'windowMinutes': 10080,
                                   'resetsAt': reset if extra_reset is None else extra_reset})
    data['result']['rateLimits']['antigravity'] = raw
    return data


def _agy_windows(snap, scope):
    rows = [r for r in snap['accounts'] if r['provider'] == 'antigravity']
    return [w for r in rows for w in r['windows'] if w.get('scope') == scope]


def test_antigravity_scopes_follow_their_own_buckets(live, monkeypatch):
    snap = live.normalize(_agy())
    assert sorted(w['remaining'] for w in _agy_windows(snap, 'gemini')) == [39, 97]
    assert [w['remaining'] for w in _agy_windows(snap, 'claude-gpt')] == [4]
    gemini, claude = live.assess('antigravity-gemini', snap), live.assess('antigravity-claude-gpt', snap)
    assert not gemini['limited'] and gemini['remaining'] == 39 and gemini['cause'] is None
    assert claude['limited'] and claude['remaining'] == 4 and claude['cause'] == 'reserve'
    assert live.assess('antigravity', snap)['limited']  # bare key stays strict
    text = json.dumps(snap)
    assert 'Gemini Models' not in text and 'Claude and GPT' not in text
    monkeypatch.setattr(live, 'snapshot', lambda **kw: snap)
    plan = hw_run._task_plan('hydrogen-agy', None, None, 'code', 'implementation', False)
    assert plan['quota'] == 'antigravity-gemini'
    with pytest.raises(hw_run.HwRunError, match='лимит antigravity-claude-gpt'):
        hw_run._task_plan('opus-agy', None, None, 'code', 'implementation', False)


def test_antigravity_gemini_weekly_97_blocks_gemini_and_claude_stays_blocked(live, monkeypatch):
    snap = live.normalize(_agy(gemini_weekly=97))
    gemini, claude = live.assess('antigravity-gemini', snap), live.assess('antigravity-claude-gpt', snap)
    assert gemini['limited'] and gemini['remaining'] == 3 and gemini['cause'] == 'reserve'
    assert claude['limited'] and claude['remaining'] == 4 and claude['cause'] == 'reserve'
    monkeypatch.setattr(live, 'snapshot', lambda **kw: snap)
    for agent in ('hydrogen-agy', 'opus-agy'):
        with pytest.raises(hw_run.HwRunError, match='лимит antigravity-'):
            hw_run._task_plan(agent, None, None, 'code', 'implementation', False)


def test_antigravity_without_buckets_uses_provider_windows(live, monkeypatch):
    snap = live.normalize(_agy(buckets=False))
    monkeypatch.setattr(live, 'snapshot', lambda **kw: snap)
    for key, agent in (('antigravity-gemini', 'hydrogen-agy'),
                       ('antigravity-claude-gpt', 'opus-agy'),
                       ('antigravity', None)):
        state = live.assess(key, snap)
        assert state['limited'] and state['cause'] == 'reserve'
        assert [w['window'] for w in state['windows']] == ['weekly']
        assert state['windows'][0]['remaining'] == 4
        if agent:
            with pytest.raises(hw_run.HwRunError, match=f'лимит {key}'):
                hw_run._task_plan(agent, None, None, 'code', 'implementation', False)


def test_antigravity_unknown_bucket_stops_every_route(live, monkeypatch):
    snap = live.normalize(_agy(extra_name='Other Models · Weekly'))
    text = json.dumps(snap)
    assert 'Other Models' not in text and 'Gemini Models' not in text
    monkeypatch.setattr(live, 'snapshot', lambda **kw: snap)
    for key, agent in (('antigravity-gemini', 'hydrogen-agy'),
                       ('antigravity-claude-gpt', 'opus-agy')):
        state = live.assess(key, snap)
        assert state['limited']
        assert 'weekly' in {w['window'] for w in state['windows']}
        assert any(w['exhausted'] and w['window'].startswith('bucket-') for w in state['windows'])
        with pytest.raises(hw_run.HwRunError, match=f'лимит {key}'):
            hw_run._task_plan(agent, None, None, 'code', 'implementation', False)


def test_antigravity_provider_flag_follows_the_bucket(live):
    # The measured five-hour reset of 0 is an expired observation and drops the provider
    # flag; this case keeps that window so the flag itself is what stops the routes.
    base = dict(gemini_weekly=10, claude_weekly=10, session=3, weekly=10,
                limited=True, fresh_five_hour=True)
    snap = live.normalize(_agy(**base))
    for key in ('antigravity-gemini', 'antigravity-claude-gpt'):
        assert live.assess(key, snap)['cause'] == 'provider_flag'
    # An exhausted aggregate does not explain the flag away.
    snap = live.normalize(_agy(**{**base, 'weekly': 100}))
    for key in ('antigravity-gemini', 'antigravity-claude-gpt'):
        assert live.assess(key, snap)['cause'] == 'provider_flag'
    snap = live.normalize(_agy(**{**base, 'claude_weekly': 100}))
    assert not live.assess('antigravity-gemini', snap)['limited']
    assert live.assess('antigravity-claude-gpt', snap)['limited']


def _blank_bucket_name(bucket, blank):
    if blank == 'empty':
        bucket['name'] = ''
    else:
        del bucket['name']


@pytest.mark.parametrize('blank', ['empty', 'missing'])
def test_blank_bucket_name_keeps_the_provider_flag_on_every_scope(live, blank):
    """Пустое или отсутствующее имя — неизвестное ведро: флаг провайдера не списывается на одно ведро."""
    raw = _agy(gemini_weekly=10, claude_weekly=90, weekly=90, limited=True, fresh_five_hour=True)
    buckets = raw['result']['rateLimits']['antigravity']['buckets']
    _blank_bucket_name(buckets[0], blank)
    buckets[2]['limited'] = True
    snap = live.normalize(raw)
    assert [live.assess(key, snap)['limited'] for key in (
        'antigravity', 'antigravity-gemini', 'antigravity-claude-gpt')] == [True, True, True]
    assert live.assess('antigravity-gemini', snap)['cause'] == 'provider_flag'

    raw = _cursor(10, 100)
    raw['result']['rateLimits']['cursor'].update(status='limited', limited=True)
    _blank_bucket_name(raw['result']['rateLimits']['cursor']['buckets'][0], blank)
    snap = live.normalize(raw)
    assert live.assess('cursor-models', snap)['cause'] == 'provider_flag'
    assert live.assess('cursor-other', snap)['limited']


def test_antigravity_limits_show_both_scopes(live):
    snap = live.normalize(_agy())
    entries = [{'id': 'hydrogen-agy', 'hw_run': {'quota': 'antigravity-gemini'}},
               {'id': 'opus-agy', 'hw_run': {'quota': 'antigravity-claude-gpt'}}]
    out = live.render(snap, entries)
    assert 'hydrogen-agy | antigravity-gemini | 39%' in out
    assert 'opus-agy | antigravity-claude-gpt | 4%' in out
    assert '| antigravity |' not in out


@pytest.mark.parametrize('kind', ['expired', 'unreadable'])
def test_antigravity_dropped_unknown_bucket_stays_closed_in_the_cache(live, tmp_path, monkeypatch, kind):
    """An unknown name that never becomes a window must still keep provider windows in force
    after the cache round-trip. The cache does not keep Orca's label."""
    monkeypatch.setenv('HW_RUN_LIMITS_CACHE', str(tmp_path / kind / 'limits.json'))
    raw = _agy(gemini_weekly=10, claude_weekly=10, weekly=96,
               extra_name='Mystery Models · Weekly', extra_used=100,
               extra_reset=0 if kind == 'expired' else None)
    if kind == 'unreadable':
        raw['result']['rateLimits']['antigravity']['buckets'][-1].pop('usedPercent')
    monkeypatch.setattr(live, '_read_orca', lambda: raw)
    first = live.snapshot()
    assert live.assess('antigravity-gemini', first)['limited']
    monkeypatch.setattr(live, '_read_orca', lambda: pytest.fail('cache not used'))
    cached = live.snapshot()
    assert cached == first
    for key in ('antigravity-gemini', 'antigravity-claude-gpt'):
        assert live.assess(key, cached)['limited']
    assert 'Mystery' not in (tmp_path / kind / 'limits.json').read_text()


def _without_scopes_known(snap):
    """Cache the installed writer (f5b69e83) stored: same windows, no marker.
    That writer had already dropped an expired bucket before saving."""
    data = json.loads(json.dumps(snap))
    for row in data['accounts']:
        row.pop('scopes_known', None)
    return data


@pytest.mark.parametrize('kind', ['cursor', 'antigravity'])
def test_old_cache_without_scopes_known_keeps_the_provider_flag(live, tmp_path, monkeypatch, kind):
    """A missing scopes_known is an older row. Surviving known names must not
    reopen the other route for the cache TTL."""
    if kind == 'cursor':
        raw = _cursor(37, 100)
        raw['result']['rateLimits']['cursor'].update(status='limited', limited=True)
        raw['result']['rateLimits']['cursor']['buckets'].append(
            {'name': 'private@example.test', 'usedPercent': 100,
             'windowMinutes': 60, 'resetsAt': 1000})
        keys = ('cursor-models', 'cursor-other')
    else:
        raw = _agy(gemini_weekly=10, claude_weekly=100, weekly=10, session=3,
                   limited=True, fresh_five_hour=True,
                   extra_name='Mystery Models · Weekly', extra_used=100, extra_reset=0)
        keys = ('antigravity-gemini', 'antigravity-claude-gpt')
    path = tmp_path / kind / 'limits.json'
    monkeypatch.setenv('HW_RUN_LIMITS_CACHE', str(path))
    fresh = live.normalize(raw)
    assert [live.assess(key, fresh)['limited'] for key in keys] == [True, True]
    live._save(path, _without_scopes_known(fresh))
    text = path.read_text()
    assert 'scopes_known' not in text and 'private@' not in text and 'Mystery' not in text
    monkeypatch.setattr(live, '_read_orca', lambda: pytest.fail('cache not used'))
    cached = live.snapshot()
    assert [live.assess(key, cached)['limited'] for key in keys] == [True, True]


def test_antigravity_buckets_survive_the_cache(live, tmp_path, monkeypatch):
    monkeypatch.setenv('HW_RUN_LIMITS_CACHE', str(tmp_path / 'cache' / 'limits.json'))
    monkeypatch.setattr(live, '_read_orca', lambda: _agy())
    first = live.snapshot()
    monkeypatch.setattr(live, '_read_orca', lambda: pytest.fail('cache not used'))
    cached = live.snapshot()
    assert cached == first
    assert not live.assess('antigravity-gemini', cached)['limited']
    assert live.assess('antigravity-claude-gpt', cached)['limited']
    assert 'Gemini Models' not in (tmp_path / 'cache' / 'limits.json').read_text()


def test_roster_agy_quota_matches_registry_vendor():
    """Each antigravity* route's quota is the scope of its registry vendor, not a guess."""
    import yaml
    sys.path.insert(0, str(Path(hw_run.__file__).resolve().parents[2] / 'orchestration'))
    import model_registry
    roster = yaml.safe_load((Path(hw_run.__file__).resolve().parents[2] / 'roster.yaml').read_text())
    families = yaml.safe_load(model_registry.registry_path().read_text())['families']
    scope_of = {'gemini': 'antigravity-gemini', 'claude': 'antigravity-claude-gpt',
                'gpt': 'antigravity-claude-gpt'}

    def vendors(block):
        if 'family' in block:
            names, seen = [block['family']], set()
            while names:
                name = names.pop()
                if name in seen:
                    continue
                seen.add(name)
                names.extend((families[name].get('uses') or []))
            return {families[name]['vendor'] for name in seen}
        found = set()
        for key, spec in (block.get('models') or {}).items():
            for mid in model_registry.recipe_ids(block.get('cli'), key, spec):
                got = model_registry.vendor_of_model(mid)
                assert got, mid
                found |= set(got)
        assert found
        return found

    seen = set()
    for entry in roster['models']:
        block = entry.get('hw_run') or {}
        quota = block.get('quota')
        if not isinstance(quota, str) or not quota.startswith('antigravity'):
            continue
        assert {scope_of[v] for v in vendors(block)} == {quota}, entry['id']
        seen.add(quota)
    assert seen == {'antigravity-gemini', 'antigravity-claude-gpt'}


def test_off_roster_model_through_a_legacy_cursor_name_uses_the_strict_cursor_quota(live, monkeypatch):
    # Codex review 15.11: cursor-composer + haiku must not ride on the Cursor Models bucket.
    monkeypatch.setattr(live, 'snapshot', lambda **kw: live.normalize(_cursor(37, 100)))
    with pytest.raises(hw_run.HwRunError, match='лимит cursor'):
        hw_run._task_plan('cursor-composer', 'haiku-5.5-thinking', None, 'check', 'review', False)
    plan = hw_run._task_plan('cursor-composer', None, None, 'check', 'review', False)
    assert plan['quota'] == 'cursor-models'
    assert live.strict('cursor-auto') == 'cursor' and live.strict('none') == 'none'


# Rendering requires the private CLI as well as the portable quota fixtures.
from test_limits_eta import ENTRIES, NOW, limits, raw, snap  # noqa: E402


def _eleven(order):
    names = ['claude', 'codex', 'cursor', 'antigravity', 'gemini', 'opencodeGo', 'kimi', 'minimax', 'grok', 'deepseek', 'zcode']
    lines = ['agents | provider | remaining | reset (UTC)  (! = ...)']
    for n in names:
        bad = n == order
        lines += [f"{'! ' if bad else ''}a-{n} | {n} | {'3%' if bad else '80%'} | 2026-01-01",
                  f'  оценка (окно 5h): текст {n}', f'  оценка (окно 7d): текст 7d {n}', f'  кто: job-{n} (a-{n}, идёт 5 с)']
    lines.append('оценка: по одному снимку Orca')
    return lines


def test_limits_output_keeps_warned_block_last_of_eleven():
    import hw_run
    src = _eleven('zcode')
    assert len(src) > 40
    out = hw_run.limits_text(src).splitlines()
    for want in src[-5:-1]:
        assert want in out


def test_limits_output_keeps_thirty_warned_blocks():
    import hw_run
    src = ['agents | provider | remaining | reset']
    for i in range(30):
        src += [f'! a{i} | p{i} | 2% | x', f'  оценка: o{i}', f'  кто: j{i} (a{i})']
    src.append('оценка: по одному снимку Orca')
    out = hw_run.limits_text(src).splitlines()
    assert all(l in out for l in src[1:-1])


def _who_output(n, secret=False):
    import hw_run
    jobs = [{'label': f'eco-1109-limits-fix-wrap-job-{i}', 'agent': 'sonnet-review-long-agent',
             'elapsed': 90000 + i * 3660} for i in range(n)]
    if secret:
        jobs[0]['label'] = 'job-sk-' + 'A' * 30
    entries = ENTRIES + [{'id': 'sonnet-review-long-agent', 'hw_run': {'quota': 'claude'}}]
    src = limits.render(snap(raw(98)), entries, now=NOW, jobs=jobs).splitlines()
    assert max(len(l) for l in src) > 180  # без переноса строка «кто» была бы обрезана
    return jobs, hw_run.limits_text(src).splitlines()


@pytest.mark.parametrize('n', [3, 8])
def test_limits_who_line_wraps_and_keeps_every_job(n):
    jobs, lines = _who_output(n)
    assert any(l.startswith('!') for l in lines)
    assert all(len(l) <= 180 for l in lines)
    joined = '\n'.join(lines)
    for job in jobs:
        assert job['label'] in joined
        assert limits._dur(job['elapsed']) in joined


def test_limits_who_wrap_still_redacts_secret():
    _, lines = _who_output(3, secret=True)
    assert 'A' * 30 not in '\n'.join(lines)
    assert all(len(l) <= 180 for l in lines)
