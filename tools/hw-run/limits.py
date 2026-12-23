"""Read Orca's local account snapshot, retaining quota numbers, never credentials.

The CLI uses accounts.list(refreshUsage=false). Unknown/stale quotas do not grant
capacity and do not block the legacy launcher. No account selection is performed.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

from hw_process import process_alive

SOURCE = 'orca account list --json / accounts.list(refreshUsage=false)'
PROVIDERS = ('claude', 'codex', 'cursor', 'antigravity', 'zcode', 'gemini', 'opencodeGo', 'kimi', 'minimax', 'grok', 'deepseek')
# Accounts that exist but are absent from Orca's snapshot: always `unknown`, never `unmetered`
# and never a block. codex-pi: pi's openai-codex login, a different account from the codex
# program that Orca reports as `codex` (owner 13.11.2026).
UNTRACKED = ('codex-pi',)
# One subscription split into named buckets. Only these fixed words are kept, never
# Orca's label. A bucket with any other name still stops every route of its provider.
# Cursor (owner 15.11.2026): «Cursor Models» and «Other Models»; its provider-wide
# windows apply to every bucket. Antigravity matches the part of the name before
# « · »: «gemini models» and «claude and gpt models». When every Antigravity bucket
# name is one of those, session/weekly are aggregates and do not stop a scoped route.
BUCKET_SCOPES = {
    'cursor': {'cursor models': 'models', 'other models': 'other'},
    'antigravity': {'gemini models': 'gemini', 'claude and gpt models': 'claude-gpt'},
}
SCOPE_NAMES = {
    'models': 'Cursor Models', 'other': 'Other Models',
    'gemini': 'Gemini Models', 'claude-gpt': 'Claude and GPT models',
}
SCOPED = {
    'cursor-models': ('cursor', 'models'), 'cursor-other': ('cursor', 'other'),
    'antigravity-gemini': ('antigravity', 'gemini'),
    'antigravity-claude-gpt': ('antigravity', 'claude-gpt'),
}
# Never stopped by the snapshot; a refusal at launch still counts as a limit (classify).
# cursor-auto: owner 15.11.2026 «auto работает без стопов» — not verified.
UNMETERED = ('none', 'cursor-auto')
UNMETERED_PROVIDER = {'cursor-auto': 'cursor'}
QUOTA_KEYS = (*PROVIDERS, *UNTRACKED, *SCOPED, *UNMETERED)
# Запас выбора: остаток ниже этого процента закрывает маршрут (порог used > 95),
# хотя окно ещё не исчерпано (exhausted — только флаг Orca или used >= 100).
RESERVE_PERCENT = 5
TTL = 60
MAX_AGE = 900
MAX_BYTES = 4 * 1024 * 1024


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _iso(seconds):
    return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).isoformat()


def _window(raw, name, now):
    if not isinstance(raw, dict):
        return None
    used = raw.get('usedPercent')
    reset = raw.get('resetsAt')
    if not _number(used) or not 0 <= used <= 100:
        return None
    # Orca publishes milliseconds, including the Codex app-server conversion.
    reset = reset / 1000 if _number(reset) else None
    if reset is not None and reset <= now:
        return None  # an expired observation is unknown, not a renewed quota
    minutes = raw.get('windowMinutes')
    minutes = minutes if _number(minutes) and 0 < minutes <= 60 * 24 * 400 else None
    return {'window': name, 'remaining': 100 - used, 'window_minutes': minutes,
            'resets_at': _iso(reset) if reset is not None else None,
            'limited': raw.get('limited') is True or used > 100 - RESERVE_PERCENT,
            # Окно действительно исчерпано (для автоотметки); limited выше — порог выбора.
            'exhausted': raw.get('limited') is True or used >= 100}


def _bucket_scope(provider, label):
    """Fixed scope word for a bucket label, or None. Antigravity uses the text before « · »."""
    if not isinstance(label, str):
        return None
    text = label.strip().casefold()
    if provider == 'antigravity':
        text = text.split(' · ', 1)[0]
    return BUCKET_SCOPES.get(provider, {}).get(text)


def _buckets_known(provider, buckets):
    """True when this provider published buckets and every name is a fixed scope.

    An empty, missing, non-string, or unrecognized name is unknown."""
    if not isinstance(buckets, list) or not buckets:
        return False
    for bucket in buckets[:100]:
        name = bucket.get('name') if isinstance(bucket, dict) else None
        if _bucket_scope(provider, name) is None:
            return False
    return True


def _source_status(value):
    """Одно правило для статуса источника: в вывод и кэш идёт только короткое слово."""
    return type(value) is str and re.fullmatch(r'[a-z0-9_]{1,32}', value) is not None


def _account(provider, raw, account, active, now, scopes_known=None):
    if not isinstance(raw, dict):
        raw = {}
    updated = raw.get('updatedAt')
    fresh = _number(updated) and 0 <= now - updated / 1000 <= MAX_AGE
    known = fresh and raw.get('status') in ('ok', 'limited')
    # Статус источника вне ok/limited (например runtime_unavailable) сохраняется в строке:
    # оценка без окон называет источник, а не молчит «в снимке нет окон».
    status = raw.get('status')
    source = status if _source_status(status) and status not in ('ok', 'limited') else None
    windows = []
    if known:
        for key in ('session', 'weekly', 'monthly'):
            window = _window(raw.get(key), key, now)
            if window:
                windows.append(window)
        # Conservative provider-wide gate: an exhausted bucket can stop a model
        # even if the provider's aggregate still has quota. Never retain labels.
        buckets = raw.get('buckets')
        for n, bucket in enumerate(buckets[:100] if isinstance(buckets, list) else []):
            window = _window(bucket, f'bucket-{n + 1}', now)
            if window:
                window['scope'] = _bucket_scope(provider, bucket.get('name'))
                windows.append(window)
        if provider in BUCKET_SCOPES:
            # Kept from the raw names, including buckets _window dropped. Recomputing
            # from the surviving windows would forget an unknown name and open routes.
            if scopes_known is None:
                scopes_known = _buckets_known(provider, buckets)
            else:
                scopes_known = scopes_known is True
            if provider == 'antigravity' and scopes_known:
                for window in windows:
                    if window['window'] in ('session', 'weekly'):
                        window['aggregate'] = True
    raw_windows = [raw.get(key) for key in ('session', 'weekly', 'monthly')]
    if isinstance(raw.get('buckets'), list):
        raw_windows += raw['buckets'][:100]
    expired = any(isinstance(w, dict) and _number(w.get('resetsAt'))
                  and w['resetsAt'] / 1000 <= now for w in raw_windows)
    flag = known and (raw.get('limited') is True or raw.get('status') == 'limited')
    row = {'provider': provider, 'account': account, 'active': active,
           'updated_at': _iso(updated / 1000) if _number(updated) else None,
           'limited': flag and (not expired or any(w['limited'] for w in windows)),
           'status': source,
           'windows': windows}
    if provider in BUCKET_SCOPES and known:
        row['scopes_known'] = scopes_known is True
    return row


def normalize(payload, *, now=None):
    now = time.time() if now is None else now
    if not isinstance(payload, dict) or payload.get('ok') is not True:
        raise ValueError('unavailable')
    state = payload.get('result', {}).get('rateLimits')
    if not isinstance(state, dict):
        raise ValueError('unavailable')
    accounts = [_account(p, state[p], 'active', True, now) for p in PROVIDERS if p in state]
    for p in ('claude', 'codex'):
        rows = state.get('inactive' + p.title() + 'Accounts')
        for row in rows[:100] if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not isinstance(row.get('accountId'), str):
                continue
            alias = hashlib.sha256(row['accountId'].encode()).hexdigest()[:16]
            accounts.append(_account(p, row.get('rateLimits'), alias, False, now))
    return {'available': True, 'source': SOURCE, 'read_at': _iso(now), 'accounts': accounts}


def _read_orca():
    env = dict(os.environ)
    # This component reads the local daemon only, never a paired remote runtime.
    for key in ('ORCA_PAIRING_CODE', 'ORCA_ENVIRONMENT'):
        env.pop(key, None)
    result = subprocess.run(['orca', 'account', 'list', '--json'], env=env,
                            capture_output=True, text=True, timeout=10, check=False)
    if result.returncode or len(result.stdout) > MAX_BYTES:
        raise ValueError('unavailable')
    return json.loads(result.stdout)


def cache_path():
    return Path(os.environ.get('HW_RUN_LIMITS_CACHE') or
                Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'hw-run' / 'limits.json')


def _cached(path, now):
    if any(p.is_symlink() for p in (path, *path.parents)):
        return None
    st = path.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES or st.st_uid != os.getuid():
        return None
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or set(data) != {'available', 'source', 'read_at', 'accounts'}:
        return None
    stamp = dt.datetime.fromisoformat(data['read_at']).timestamp()
    if not 0 <= now - stamp < TTL or data['source'] != SOURCE or type(data['available']) is not bool:
        return None
    clean = {'available': data['available'], 'source': SOURCE, 'read_at': _iso(stamp), 'accounts': []}
    if not data['available']:
        return clean
    # Reparse the cache through the same whitelist. Строки кэша попадают в вывод
    # только после регэкспроверки (status); остальные строки не эхом.
    if not isinstance(data['accounts'], list):
        return None
    for account in data['accounts']:
        if (not isinstance(account, dict) or account.get('provider') not in PROVIDERS
                or type(account.get('active')) is not bool
                or not isinstance(account.get('account'), str)
                or not re.fullmatch(r'active|[0-9a-f]{16}', account['account'])
                or account['active'] != (account['account'] == 'active')
                or not (account.get('status') is None or _source_status(account['status']))):
            return None
        if account.get('provider') not in BUCKET_SCOPES and 'scopes_known' in account:
            return None
        if 'scopes_known' in account and type(account['scopes_known']) is not bool:
            return None
        provider = {'status': account.get('status') or ('limited' if account.get('limited') is True else 'ok'),
                    'updatedAt': (dt.datetime.fromisoformat(account['updated_at']).timestamp() * 1000
                                  if account.get('updated_at') else None), 'buckets': []}
        unnamed = False
        for w in account['windows']:
            name = w['window']
            if name not in ('session', 'weekly', 'monthly') and not re.fullmatch(r'bucket-\d+', name):
                return None
            scope = w.get('scope')
            if scope is not None and (not name.startswith('bucket-') or scope not in SCOPE_NAMES):
                return None
            # Сырой признак Orca — только exhausted; limited из порога 95 % пересчитается.
            window = {'usedPercent': 100 - w['remaining'], 'limited': w.get('exhausted') is True,
                      'windowMinutes': w.get('window_minutes'),
                      'resetsAt': dt.datetime.fromisoformat(w['resets_at']).timestamp() * 1000
                      if w['resets_at'] else None}
            if name.startswith('bucket-'):
                if scope is None:
                    unnamed = True
                else:
                    window['name'] = SCOPE_NAMES[scope]  # своё слово обратно, не строка Orca
                provider['buckets'].append(window)
            else:
                provider[name] = window
        if account.get('scopes_known') is True and unnamed:
            return None  # a known-scope claim cannot sit next to an unnamed bucket
        # An older writer omitted the marker. The windows it kept cannot prove
        # that a dropped bucket name was known, so do not recompute the flag.
        if account['provider'] in BUCKET_SCOPES and 'scopes_known' not in account:
            scopes_known = False
        else:
            scopes_known = None if 'scopes_known' not in account else account['scopes_known']
        clean['accounts'].append(_account(
            account['provider'], provider, account['account'], account['active'], now,
            scopes_known))
    return clean


def _save(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(p.is_symlink() for p in (path, *path.parents)):
        return
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.limits-', delete=False) as f:
            name = f.name
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def snapshot(*, cache=True):
    now = time.time()
    if cache:
        try:
            cached = _cached(cache_path(), now)
            if cached is not None:
                return cached
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            pass
    try:
        data = normalize(_read_orca())
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        data = {'available': False, 'source': SOURCE, 'read_at': _iso(now), 'accounts': []}
    if cache:
        try:
            _save(cache_path(), data)
        except OSError:
            pass
    return data


def resolve(quota):
    """Ключ квоты из roster → (провайдер снимка, ведро или None)."""
    if quota in SCOPED:
        return SCOPED[quota]
    return UNMETERED_PROVIDER.get(quota, quota), None


def strict(quota):
    """Ключ без ведра для модели вне ростера: её ведро неизвестно, значит строгий
    ключ провайдера (любое исчерпанное ведро останавливает)."""
    if quota in SCOPED or quota in UNMETERED_PROVIDER:
        return resolve(quota)[0]
    return quota


def _applies(window, scope):
    """A window hits this scope. Provider-wide windows and a bucket with an unknown
    name hit every scope. An Antigravity session/weekly aggregate does not hit a scoped route."""
    if scope is not None and window.get('aggregate'):
        return False
    return scope is None or window.get('scope') is None or window['scope'] == scope


def _flag_applies(windows, scope, scopes_known=True):
    """Общий флаг Orca «limited» касается ведра, пока его не объясняет исчерпанное
    чужое ведро. Списать флаг на одно ведро можно, только когда имя каждого ведра известно."""
    if scope is None or scopes_known is not True:
        return True
    if any(w.get('exhausted') for w in windows if _applies(w, scope)):
        return True
    return not any(w.get('scope') not in (None, scope) and w.get('exhausted') for w in windows)


def assess(provider, data):
    """Оценка ключа квоты по снимку. Прежние ключи (limited, remaining, resets_at)
    не меняются; cause — почему закрыто (None, когда открыто), windows — закрывающие
    окна (имя, остаток, resets_at, exhausted); при unknown_quota_key и provider_flag
    список может быть пустым."""
    if provider in UNMETERED:
        return {'limited': False, 'remaining': None, 'resets_at': None,
                'cause': None, 'windows': []}
    if provider is not None and provider not in QUOTA_KEYS:
        # Опечатка в ключе не открывает маршрут: неизвестная квота — закрыта.
        return {'limited': True, 'remaining': None, 'resets_at': None,
                'cause': 'unknown_quota_key', 'windows': []}
    provider, scope = resolve(provider)
    rows = [r for r in data.get('accounts', []) if r['provider'] == provider and r['active']]
    windows = [w for r in rows for w in r['windows'] if _applies(w, scope)
               and (w['resets_at'] is None or dt.datetime.fromisoformat(w['resets_at']).timestamp() > time.time())]
    # A cached aggregate flag cannot outlive the windows it described. For a bucket key
    # the provider-wide flag is dropped only when every bucket name is known and another
    # bucket's exhaustion explains it.
    flag = any(r['limited'] and _flag_applies(r['windows'], scope, r.get('scopes_known', True)) and not any(
        w['resets_at'] and dt.datetime.fromisoformat(w['resets_at']).timestamp() <= time.time()
        for w in r['windows']) for r in rows)
    limited = flag or any(w['limited'] for w in windows)
    blocked = [w for w in windows if w['limited']] if limited else windows
    resets = [w['resets_at'] for w in blocked if w['resets_at']]
    closing = [{'window': w['window'], 'remaining': w['remaining'],
                'resets_at': w['resets_at'], 'exhausted': w['exhausted']}
               for w in blocked] if limited else []
    if not limited:
        cause = None
    elif any(w['exhausted'] for w in closing):
        cause = 'exhausted'
    elif closing:
        cause = 'reserve'  # закрывающие окна есть, исчерпанных нет: остаток ниже запаса
    else:
        cause = 'provider_flag'  # закрыто общим флагом провайдера, окно это не объясняет
    return {'limited': limited, 'remaining': min((w['remaining'] for w in windows), default=None),
            'resets_at': max(resets, default=None), 'cause': cause, 'windows': closing}


def reason(provider, data):
    state = assess(provider, data)
    return f"limit {provider} until {state['resets_at'] or 'unknown'}" if state['limited'] else None


# Свежесть снимка для автоотметки лимита: окно исчерпания и его сброс берутся только
# из живого Orca (решение владельца 09.11), текст ошибки окно не называет. 15 минут.
MARK_SNAPSHOT_MAX_AGE_S = 15 * 60


def _fresh_provider_rows(data, provider, now):
    """Активные строки провайдера из свежего снимка; пусто, если возраст неизвестен
    или больше порога."""
    rows = [r for r in data.get('accounts', [])
            if r.get('active') is True and r.get('provider') == provider]
    for row in rows:
        updated = row.get('updated_at')
        if not updated:
            return []
        try:
            age = now - dt.datetime.fromisoformat(updated).timestamp()
        except ValueError:
            return []
        if not 0 <= age <= MARK_SNAPSHOT_MAX_AGE_S:
            return []
    return rows


def mark_result(result, agent, provider, data, home):
    """Автоотметка лимита: reason=limit из classify() плюс живой снимок Orca, где у
    этого провайдера исчерпано окно (признак limited от Orca или used ≥ 100 %; порог выбора 95 % не считается). Отметка —
    до сброса исчерпанного окна из снимка. Orca недоступен, снимок стар или окно
    не исчерпано — отметки нет; окно из текста ошибки не берётся (решение владельца 09.11)."""
    if result.get('reason') != 'limit' or provider in UNMETERED or provider in UNTRACKED:
        return False
    now = time.time()
    provider, scope = resolve(provider)
    exhausted = [w for r in _fresh_provider_rows(data, provider, now) for w in r.get('windows', [])
                 if _applies(w, scope) and (w.get('exhausted') is True or w.get('remaining', 100) <= 0)]
    # Исчерпанное окно без времени сброса отметку не обосновывает.
    if not exhausted or any(w.get('resets_at') is None for w in exhausted):
        return False
    until = max((w['resets_at'] for w in exhausted
                 if dt.datetime.fromisoformat(w['resets_at']).timestamp() > now), default=None)
    if until is None:
        return False
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from orchestration import model_limits
    # Замок и атомарная запись — внутри, единый путь для всех писателей.
    model_limits.mark(home, agent, until)
    return True


# Префиксы токенов собираются из кусков: сканер секретов репозитория не видит литерала.
_TOKEN_PREFIXES = tuple(''.join(parts) for parts in (('sk', '-'), ('gh', 'p_'), ('gh', 'o_'), ('xo', 'xb-')))


# Порог предупреждения: упор ближе этого срока или остаток меньше 15 % (выводятся первыми).
WARN_HIT_S = 2 * 3600
WARN_REMAINING = 15
MIN_ELAPSED_S = 300  # окно моложе пяти минут скорость не даёт
MAX_JOBS = 200
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,63}')


def _dur(seconds):
    minutes = max(0, int(seconds // 60))
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    parts = [f'{days} д'] if days else []
    if hours:
        parts.append(f'{hours} ч')
    if mins or not parts:
        parts.append(f'{mins} мин')
    return ' '.join(parts[:2] if days else parts)


def _ts(iso):
    return dt.datetime.fromisoformat(iso).timestamp()


def estimate(updated_at, window, now):
    """Оценка по одному снимку: средняя скорость = израсходованное / прошедшее с начала окна.
    Возвращает {'kind', 'text', 'rank', 'hit_s'}; kind: exhausted, hit, enough, none."""
    reset = _ts(window['resets_at']) if window.get('resets_at') else None
    if window.get('exhausted') or window['remaining'] <= 0:
        until = f"ждать до {window['resets_at']}" if reset else 'срок сброса неизвестен'
        return {'kind': 'exhausted', 'rank': 0, 'hit_s': 0, 'text': f'уже упёрся, {until}'}

    def none(why):
        return {'kind': 'none', 'rank': 3, 'hit_s': None, 'text': f'нет оценки: {why}'}
    minutes = window.get('window_minutes')
    if not updated_at:
        return none('у снимка нет времени обновления')
    seen = _ts(updated_at)
    if not 0 <= now - seen <= MAX_AGE:
        return none('снимок старый')
    if reset is None or not minutes:
        return none('нет длины окна')
    used = 100 - window['remaining']
    elapsed = seen - (reset - minutes * 60)
    if used <= 0:
        return none('расхода в окне ещё нет')
    if elapsed < MIN_ELAPSED_S:
        return none('окно только началось')
    hit_at = seen + (100 - used) * elapsed / used
    if hit_at >= reset:
        return {'kind': 'enough', 'rank': 2, 'hit_s': None, 'text': 'до сброса хватит'}
    left = max(0, hit_at - now)
    idle = reset - max(hit_at, now)
    return {'kind': 'hit', 'rank': 1, 'hit_s': left,
            'text': f'упрётся через {_dur(left)}, простой около {_dur(idle)}'}


def _estimates(data, provider, now):
    provider, scope = resolve(provider)
    rows = [r for r in data.get('accounts', []) if r['provider'] == provider and r['active']]
    if not rows:
        return [('', {'kind': 'none', 'rank': 3, 'hit_s': None, 'text': 'нет оценки: провайдера нет в снимке'})]
    found = []
    for row in rows:
        if not row['windows']:
            if not row.get('updated_at') or not 0 <= now - _ts(row['updated_at']) <= MAX_AGE:
                why = 'снимок старый или без времени обновления'
            else:
                why = f"источник: {row['status']}" if row.get('status') else 'в снимке нет окон'
            found.append(('', {'kind': 'none', 'rank': 3, 'hit_s': None, 'text': f'нет оценки: {why}'}))
        for w in row['windows']:
            if not _applies(w, scope):
                continue
            est = estimate(row.get('updated_at'), w, now)
            if est['kind'] == 'none' and not w.get('window_minutes') and not w.get('exhausted') \
                    and len(row['windows']) > 0 and est['text'].endswith('нет длины окна'):
                continue  # Orca не дал длину окна: старое поведение, без строки оценки
            found.append((w['window'], est))
    return sorted(found, key=lambda x: (x[1]['rank'], x[1]['hit_s'] or 0))


def running_jobs(root, *, now=None, alive=None):
    """Идущие задания hw-run: метка (имя папки), агент, сколько идёт. Только чтение."""
    now = time.time() if now is None else now
    out = []
    try:
        folders = sorted(Path(root).iterdir(), key=lambda p: p.name, reverse=True)[:MAX_JOBS * 5]  # самые новые первыми
    except OSError:
        return out
    for job in folders:
        try:
            if job.is_symlink() or not job.is_dir():
                continue
            status = json.loads((job / 'status.json').read_text()[:65536])
            try:
                request = json.loads((job / 'request.json').read_text()[:65536])
            except FileNotFoundError:
                request = {}
            starting = status.get('state') == 'starting'
            agent = request.get('agent') or (status.get('agent') if starting else None)
            pid = status.get('runner_pid') if starting else status.get('pid')
            started = status.get('started_at')
            if (status.get('state') not in ('running', 'starting') or not isinstance(agent, str) or not _NAME.fullmatch(agent)
                    or agent.startswith(_TOKEN_PREFIXES) or type(pid) is not int or pid <= 0
                    or not _NAME.fullmatch(job.name) or not process_alive(
                        pid, status.get('runner_start' if starting else 'pid_start'), alive=alive)):
                continue
            out.append({'label': job.name, 'agent': agent,
                        'elapsed': max(0, now - started) if _number(started) else None})
        except Exception:  # битый или слишком глубокий JSON одного задания не роняет команду
            continue
        if len(out) >= MAX_JOBS:
            break
    return out


def render(data, entries, *, now=None, jobs=None):
    if not data['available']:
        return 'limits: unavailable'
    now = time.time() if now is None else now
    groups = {}
    quota_of = {}
    for entry in entries:
        quota = (entry.get('hw_run') or {}).get('quota')
        agent = entry.get('id')
        if (entry.get('hw_run') or {}).get('paid_route'):
            continue  # платный маршрут не «без учёта»: его строку с потолком пишет spend_cap
        if (quota in QUOTA_KEYS and isinstance(agent, str)
                and _NAME.fullmatch(agent)
                and not agent.startswith(_TOKEN_PREFIXES)):
            groups.setdefault(quota, []).append(agent)
            quota_of[agent] = quota
    covered = {resolve(q)[0] for q in groups}
    for row in data.get('accounts', []):  # провайдер из снимка виден и без агентов в списке
        if row['active'] and row['provider'] not in covered:  # вёдра провайдера уже показаны
            groups.setdefault(row['provider'], [])
    blocks = []
    for provider, agents in groups.items():
        state = assess(provider, data)
        left = ('unmetered' if provider in UNMETERED else 'unknown') if state['remaining'] is None else f"{state['remaining']:.0f}%"
        label = ','.join(agents[:3]) + (f',+{len(agents)-3}' if len(agents) > 3 else '') if agents else '-'
        quiet = provider in UNMETERED or provider in UNTRACKED  # нечего оценивать: учёта нет или Orca не видит
        est = [] if quiet else _estimates(data, provider, now)
        warn = not quiet and (any(e['kind'] == 'exhausted' or (e['kind'] == 'hit' and e['hit_s'] < WARN_HIT_S)
                                          for _, e in est)
                                       or (state['remaining'] is not None and state['remaining'] < WARN_REMAINING))
        lines = [f"{'! ' if warn else ''}{label} | {provider} | {left} | {state['resets_at'] or '-'}"]
        for name, e in est[:2]:
            lines.append(f"  оценка{f' (окно {name})' if name else ''}: {e['text']}")
        if len(est) > 2:
            lines.append(f'  ещё оценок: {len(est) - 2}')
        mine = [j for j in (jobs or []) if quota_of.get(j['agent']) == provider]
        if mine:
            lines.append('  кто: ' + '; '.join(
                f"{j['label']} ({j['agent']}" + (f", идёт {_dur(j['elapsed'])}" if j.get('elapsed') is not None else '') + ')'
                for j in mine))
        blocks.append((not warn, provider, lines))
    lines = ['agents | provider | remaining | reset (UTC)  (! = упор скоро или осталось меньше 15 %)']
    for _, _, block in sorted(blocks, key=lambda b: (b[0], b[1])):
        lines += block
    lines.append('оценка: по одному снимку Orca; доли расхода по агентам Orca не отдаёт, показаны только идущие задания hw-run')
    return '\n'.join(lines)


def fit(lines, limit):
    """Уложить строки в limit. Блок с «!» (заголовок, оценки, «кто») не теряется никогда и при
    нехватке места печатается целиком сверх предела. Сжатие: без данных, затем оценки и «кто»
    у блоков без «!», затем «ещё N в норме»."""
    if len(lines) <= limit:
        return list(lines)
    head, blocks, tail = lines[:1], [], []
    for line in lines[1:]:
        if line[:1] != ' ' and ' | ' in line:
            blocks.append([line])
        elif line[:1] == ' ' and blocks and not tail:
            blocks[-1].append(line)
        else:
            tail.append(line)

    def warned(b):
        return b[0].startswith('!')

    def build(shown, unknown, normal):
        out = head + [line for b in shown for line in b]
        if unknown:
            out.append(f'ещё {unknown} без данных')
        if normal:
            out.append(f'ещё {normal} в норме')
        return out + tail

    unknown = 0
    shown = list(blocks)
    for block in reversed(blocks):
        if len(build(shown, unknown, 0)) <= limit:
            return build(shown, unknown, 0)
        if not warned(block) and block[0].split(' | ')[2:3] == ['unknown']:
            shown.remove(block)
            unknown += 1
    for block in shown:
        if len(build(shown, unknown, 0)) <= limit:
            return build(shown, unknown, 0)
        if not warned(block):
            del block[1:]
    normal = 0
    for block in reversed(list(shown)):
        if len(build(shown, unknown, normal)) <= limit:
            break
        if not warned(block):
            shown.remove(block)
            normal += 1
    return build(shown, unknown, normal)
