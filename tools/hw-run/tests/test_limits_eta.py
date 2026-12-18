"""Оценка упора в лимит: подставной снимок Orca, часы и каталог заданий. Сеть и демон не нужны."""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import limits

NOW = 1_800_000_000.0
H = 3600


def raw(used, *, start_ago=H, minutes=300, updated_ago=0, key='session', **extra):
    """Окно началось start_ago секунд назад, длится minutes минут."""
    reset = NOW - start_ago + (minutes or 300) * 60
    window = {'usedPercent': used, 'resetsAt': reset * 1000}
    if minutes is not None:
        window['windowMinutes'] = minutes
    return {'ok': True, 'result': {'rateLimits': {'claude': {
        'status': 'ok', 'updatedAt': (NOW - updated_ago) * 1000, key: window, **extra}},
        'email': 'private@example.test', 'token': 'sk-do-not-echo'}}


def snap(payload):
    return limits.normalize(payload, now=NOW)


ENTRIES = [{'id': 'sonnet', 'hw_run': {'quota': 'claude'}}]


def text(payload, jobs=None):
    return limits.render(snap(payload), ENTRIES, now=NOW, jobs=jobs or [])


def test_estimate_and_running_agent_named():
    # 40 % за 1 ч из 5 ч: 100 % через 1,5 ч от снимка, до сброса 4 ч -> простой около 2 ч 30 мин
    out = text(raw(40), jobs=[{'label': 'job-1', 'agent': 'sonnet', 'elapsed': 600}])
    assert 'оценка' in out and 'упрётся через 1 ч 30 мин' in out and 'простой около 2 ч 30 мин' in out
    assert 'sonnet' in out and 'job-1' in out and '10 мин' in out
    assert 'claude' in out  # строка claude выводится, хотя агентов в списке может не быть


def test_enough_until_reset():
    out = text(raw(10))
    assert '  оценка (окно session): до сброса хватит' in out


def test_zero_used_no_estimate():
    out = text(raw(0))
    assert '  оценка (окно session): нет оценки' in out


def test_window_just_started_no_divide_by_zero():
    out = text(raw(5, start_ago=0))
    assert 'нет оценки' in out
    out = text(raw(5, start_ago=-100))  # начало в будущем
    assert 'нет оценки' in out


def test_stale_or_empty_updated_no_estimate():
    assert 'нет оценки' in text(raw(40, updated_ago=86400))
    p = raw(40)
    p['result']['rateLimits']['claude'].pop('updatedAt')
    assert 'нет оценки' in text(p)


def test_already_full_waits():
    out = text(raw(100))
    assert 'уже упёрся, ждать до' in out


def test_unknown_provider_and_no_window_minutes():
    out = limits.render(snap(raw(40)), [{'id': 'x', 'hw_run': {'quota': 'codex'}}], now=NOW, jobs=[])
    assert 'codex' in out and 'нет оценки' in out
    out = text(raw(40, minutes=None))
    assert '  оценка' not in out  # старое поведение: без строки оценки
    assert '60%' in out


def test_warning_providers_first():
    p = raw(40)
    p['result']['rateLimits']['codex'] = {'status': 'ok', 'updatedAt': NOW * 1000,
        'weekly': {'usedPercent': 1, 'windowMinutes': 10080, 'resetsAt': (NOW + 100000) * 1000}}
    out = limits.render(snap(p), [{'id': 'a', 'hw_run': {'quota': 'codex'}}, *ENTRIES], now=NOW, jobs=[])
    lines = [l for l in out.splitlines() if '|' in l]
    assert lines[1].startswith('! ') and 'claude' in lines[1]


def test_low_remaining_warns_even_without_estimate():
    out = text(raw(90, start_ago=0, minutes=300))
    assert '! ' in out


def dead(status):
    """Провайдер в снимке есть, статус источника задан, окон нет (демон Orca не ответил)."""
    return {'ok': True, 'result': {'rateLimits': {'claude': {
        'status': status, 'updatedAt': NOW * 1000}}}}


def test_unavailable_source_status_is_named_not_missing_windows():
    out = text(dead('runtime_unavailable'))
    assert 'источник: runtime_unavailable' in out
    assert 'в снимке нет окон' not in out


def test_source_status_survives_cache_roundtrip(tmp_path):
    path = tmp_path / 'limits.json'
    limits._save(path, snap(dead('unavailable')))
    cached = limits._cached(path, NOW + 30)
    assert cached is not None
    row = next(r for r in cached['accounts'] if r['provider'] == 'claude')
    assert row['status'] == 'unavailable'
    out = limits.render(cached, ENTRIES, now=NOW + 30, jobs=[])
    assert 'источник: unavailable' in out


def test_unsafe_source_status_is_not_echoed():
    out = text(dead('sk-do-not-echo; rm -rf /'))
    assert 'sk-do-not-echo' not in out
    assert 'в снимке нет окон' in out


def test_ok_source_with_no_windows_keeps_old_text():
    out = text(dead('ok'))
    assert 'в снимке нет окон' in out
    assert 'источник:' not in out


def test_extra_fields_not_in_output_or_cache(tmp_path, monkeypatch):
    p = raw(40, junk={'secret': 'sk-do-not-echo'})
    out = text(p)
    assert 'private@' not in out and 'sk-do-not-echo' not in out
    monkeypatch.setenv('HW_RUN_LIMITS_CACHE', str(tmp_path / 'c' / 'limits.json'))
    monkeypatch.setattr(limits, '_read_orca', lambda: p)
    monkeypatch.setattr(limits.time, 'time', lambda: NOW)
    limits.snapshot()
    cached = (tmp_path / 'c' / 'limits.json').read_text()
    assert 'private@' not in cached and 'sk-do-not-echo' not in cached and 'junk' not in cached
    assert '"window_minutes": 300' in cached
    again = limits.snapshot()  # из кэша окно сохраняет длину
    assert again['accounts'][0]['windows'][0]['window_minutes'] == 300


def test_running_jobs_from_fake_dir(tmp_path):
    for name, state, pid, agent in (('j-live', 'running', 11, 'sonnet'), ('j-dead', 'running', 12, 'sonnet'),
                                    ('j-done', 'done', 11, 'sonnet')):
        d = tmp_path / name
        d.mkdir()
        (d / 'request.json').write_text(json.dumps({'agent': agent}))
        (d / 'status.json').write_text(json.dumps({'state': state, 'pid': pid, 'started_at': NOW - 120}))
    rows = limits.running_jobs(tmp_path, now=NOW, alive=lambda pid: pid == 11)
    assert rows == [{'label': 'j-live', 'agent': 'sonnet', 'elapsed': 120}]
    out = text(raw(40), jobs=rows)
    assert 'sonnet' in out and '2 мин' in out


def test_starting_job_is_shown_before_request_exists(tmp_path):
    job = tmp_path / 'j-starting'
    job.mkdir()
    (job / 'status.json').write_text(json.dumps({'state': 'starting', 'runner_pid': 11,
                                                 'agent': 'sonnet', 'started_at': NOW - 5}))
    assert limits.running_jobs(tmp_path, now=NOW, alive=lambda pid: pid == 11) == [
        {'label': 'j-starting', 'agent': 'sonnet', 'elapsed': 5}]


def test_honest_share_line():
    assert 'доли расхода по агентам' in text(raw(40))


def _job(root, name, state='running', pid=11, text=None):
    d = root / name
    d.mkdir()
    (d / 'request.json').write_text(text or json.dumps({'agent': 'sonnet'}))
    (d / 'status.json').write_text(text or json.dumps({'state': state, 'pid': pid, 'started_at': NOW - 5}))


def test_running_job_not_lost_behind_many_finished(tmp_path):
    for i in range(1100):
        _job(tmp_path, f'j-{i:05d}', state='done')
    _job(tmp_path, 'j-99999')
    rows = limits.running_jobs(tmp_path, now=NOW, alive=lambda pid: True)
    assert [r['label'] for r in rows] == ['j-99999']


def test_broken_and_deep_json_job_is_skipped(tmp_path):
    _job(tmp_path, 'j-a-deep', text='[' * 200000)
    _job(tmp_path, 'j-b-broken', text='{oops')
    _job(tmp_path, 'j-c-ok')
    rows = limits.running_jobs(tmp_path, now=NOW, alive=lambda pid: True)
    assert [r['label'] for r in rows] == ['j-c-ok']


def _many_providers(n_unknown):
    lines = ['agents | provider | remaining | reset (UTC)  (! = ...)']
    lines += ['! sonnet | claude | 4% | 2026-01-01', '  оценка: уже упёрся, ждать до x', '  кто: j-1 (sonnet, идёт 5 с)']
    for i in range(n_unknown):
        lines += [f'a{i} | p{i} | unknown | -', '  оценка: нет оценки: провайдера нет в снимке']
    lines.append('оценка: по одному снимку Orca')
    return lines


def test_fit_keeps_warnings_and_who_drops_unknown():
    out = limits.fit(_many_providers(30), 40)
    assert len(out) <= 40
    assert any(l.startswith('! sonnet') for l in out)
    assert any('кто: j-1' in l for l in out) and any('уже упёрся' in l for l in out)
    assert any(l.startswith('ещё ') and 'без данных' in l for l in out)
    assert limits.fit(_many_providers(2), 40) == _many_providers(2)


def test_reset_in_past_does_not_crash():
    out = text(raw(40, start_ago=10 * H, minutes=300))
    assert 'claude' in out


def test_old_cache_without_window_minutes_reads(tmp_path, monkeypatch):
    cache = tmp_path / 'c' / 'limits.json'
    monkeypatch.setenv('HW_RUN_LIMITS_CACHE', str(cache))
    monkeypatch.setattr(limits, '_read_orca', lambda: raw(40))
    monkeypatch.setattr(limits.time, 'time', lambda: NOW)
    limits.snapshot()
    data = json.loads(cache.read_text())
    for a in data['accounts']:
        for w in a['windows']:
            w.pop('window_minutes', None)
    cache.write_text(json.dumps(data))
    monkeypatch.setattr(limits, '_read_orca', lambda: (_ for _ in ()).throw(AssertionError('cache expected')))
    again = limits.snapshot()
    assert again['available'] and again['accounts'][0]['windows'][0].get('window_minutes') is None
    assert '  оценка' not in limits.render(again, ENTRIES, now=NOW, jobs=[])
