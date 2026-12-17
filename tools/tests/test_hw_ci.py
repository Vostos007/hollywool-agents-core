"""CLI contract: only a fake gh on PATH and a virtual clock, never GitHub."""
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHA = "a" * 40


def test_output_defaults_to_user_home_and_allows_overrides(monkeypatch, tmp_path):
    from tools import hw_ci

    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("AGENTS_HOME", str(tmp_path / "agents"))
    monkeypatch.delenv("HW_CI_OUT", raising=False)
    args = ["status", "--pr", "1"]
    assert hw_ci.parse_args(args).out == tmp_path / "user/.cache/hw-ci"
    monkeypatch.setenv("HW_CI_OUT", str(tmp_path / "override"))
    assert hw_ci.parse_args(args).out == tmp_path / "override"
    assert hw_ci.parse_args(args + ["--out", str(tmp_path / "explicit")]).out == tmp_path / "explicit"


def run_row(rid=1, status="in_progress", conclusion="", workflow="ci"):
    return dict(databaseId=rid, status=status, conclusion=conclusion,
                workflowName=workflow, name=workflow, attempt=1,
                createdAt="2026-01-01T00:00:00Z", updatedAt="2026-01-01T00:10:00Z")


@pytest.fixture
def cli(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    scenario = tmp_path / "scenario.json"
    calls = tmp_path / "calls.jsonl"
    sleeps = tmp_path / "sleep"
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("HW_CI_NOW", "1000000")
    monkeypatch.setenv("HW_CI_SLEEP_HOOK", str(sleeps))
    monkeypatch.setenv("HW_GH_BUDGET_STATE", str(tmp_path / "budget.json"))
    monkeypatch.delenv("HW_CI_GH_BUDGET", raising=False)
    fake = bindir / "gh"
    fake.write_text('''#!/usr/bin/env python3
import json, sys
from pathlib import Path
sc = json.loads(Path(SCENARIO).read_text())
args = sys.argv[1:]
sleep = Path(SLEEP)
t = 1000000 + sum(map(float, sleep.read_text().splitlines())) if sleep.exists() else 1000000
log = Path(CALLS)
old = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
with log.open('a') as f: f.write(json.dumps([t, args]) + '\\n')
if sc.get('error'): sys.stderr.write('gh unavailable'); sys.exit(1)
if args[:2] == ['api', 'rate_limit']:
    if sc.get('bad_json'): print('{'); sys.exit(0)
    low = t < sc.get('low_until', 0) or t >= sc.get('low_since', 1e20)
    print(json.dumps(dict(remaining=20 if low else 5000, reset=sc.get('reset', sc.get('low_until', 0)-30))))
elif args[:2] == ['pr', 'view']: print(json.dumps(dict(headRefOid='a'*40)))
elif args[:2] == ['run', 'list']:
    if '--workflow' in args:
        print(json.dumps(sc.get('history', [])))
    else:
        n = sum(a[:2] == ['run', 'list'] and '--commit' in a for _, a in old)
        rows = sc.get('runs', [])
        if sc.get('lists'): rows = sc['lists'][min(n, len(sc['lists'])-1)]
        if t >= sc.get('finish_at', 1e20):
            rows = [dict(r, status='completed', conclusion='success') for r in rows]
        print(json.dumps([] if n < sc.get('empty_lists', 0) else rows))
elif args[:2] == ['run', 'view']:
    if '--log-failed' in args:
        if sc.get('log403'): sys.stderr.write('HTTP 403'); sys.exit(1)
        print(sc.get('log', 'FAILED step'))
    else:
        rows = sc.get('views', sc['runs'])
        row = next(r.copy() for r in rows if str(r['databaseId']) == args[2])
        if t >= sc.get('finish_at', 1e20): row.update(status='completed', conclusion='success')
        print(json.dumps(row))
else: sys.stderr.write('unexpected gh call'); sys.exit(1)
'''.replace('SCENARIO', repr(str(scenario))).replace('SLEEP', repr(str(sleeps))).replace('CALLS', repr(str(calls))))
    fake.chmod(0o755)

    def invoke(state, *args):
        scenario.write_text(json.dumps(state))
        return subprocess.run([str(ROOT / 'bin/hw-ci'), *args, '--repo', 'o/r',
                               '--out', str(tmp_path / 'out')], text=True,
                              capture_output=True, timeout=10)
    return invoke, calls, sleeps, tmp_path


@pytest.mark.parametrize('target', [('--sha', SHA), ('--pr', '12')])
def test_status_completed_target_uses_one_discovery(cli, target):
    invoke, calls, _, _ = cli
    r = invoke(dict(runs=[run_row(1, 'completed', 'success')]), 'status', *target)
    assert r.returncode == 0
    assert r.stdout.splitlines()[-1] == 'ALL_GREEN'
    args = [a for _, a in call_log(calls)]
    assert sum(a[:2] == ['run', 'list'] for a in args) == 1
    assert sum(a[:2] == ['run', 'view'] for a in args) == 0


def test_completed_run_attempt_is_refreshed(cli):
    invoke, calls, _, _ = cli
    old = run_row(1, 'completed', 'success')
    retry = dict(run_row(1), attempt=2)
    r = invoke(dict(runs=[old, run_row(2)], views=[retry, run_row(2)], finish_at=1000240),
               'wait', '--sha', SHA)
    assert r.returncode == 0
    assert 'success run=1 attempt=2' in r.stdout
    assert any(a[:3] == ['run', 'view', '1'] for _, a in call_log(calls))


def test_late_workflow_prevents_green(cli):
    invoke, _, _, _ = cli
    green = run_row(1, 'completed', 'success')
    late = run_row(2)
    r = invoke(dict(runs=[green, late], lists=[[green], [green, late]]),
               'wait', '--sha', SHA, '--timeout-min', '5')
    assert r.returncode == 2
    assert 'ALL_GREEN' not in r.stdout
    assert 'run=2' in r.stdout


def test_gh_timeout_is_bounded_and_wait_retries(monkeypatch, tmp_path):
    import sys
    sys.path.insert(0, str(ROOT / 'tools'))
    import hw_ci
    elapsed = [0.0]
    monkeypatch.setattr(hw_ci.time, 'monotonic', lambda: elapsed[0])
    monkeypatch.setattr(hw_ci.time, 'time', lambda: 1000000 - elapsed[0]*10)
    monkeypatch.delenv('HW_CI_NOW', raising=False)
    monkeypatch.delenv('HW_CI_SLEEP_HOOK', raising=False)
    monkeypatch.setattr(hw_ci, 'sleep', lambda seconds: elapsed.__setitem__(0, elapsed[0]+seconds))
    timeouts = []

    def hung(command, **kwargs):
        timeouts.append(kwargs.get('timeout'))
        elapsed[0] += kwargs.get('timeout', 0)
        raise subprocess.TimeoutExpired(command, kwargs.get('timeout', 0))

    monkeypatch.setattr(hw_ci.subprocess, 'run', hung)
    assert hw_ci.main(['wait', '--repo', 'o/r', '--sha', SHA, '--timeout-min', '2',
                       '--out', str(tmp_path / 'out')]) == 2
    assert timeouts and all(0 < t <= 60 for t in timeouts)
    assert elapsed[0] == 120


@pytest.mark.parametrize('kind', ['symlink', 'directory', 'fifo'])
def test_failed_log_refuses_nonregular_output(cli, kind):
    invoke, _, _, tmp = cli
    out = tmp / 'out'
    out.mkdir()
    path = out / '1.failed.txt'
    victim = tmp / 'victim'
    victim.write_text('keep')
    if kind == 'symlink': path.symlink_to(victim)
    elif kind == 'directory': path.mkdir()
    else: os.mkfifo(path)
    r = invoke(dict(runs=[run_row(1, 'completed', 'failure')]), 'status', '--sha', SHA)
    assert 'refusing log write' in r.stderr
    assert victim.read_text() == 'keep'


def test_final_discovery_refreshes_new_completed_run(cli):
    invoke, _, _, _ = cli
    green = run_row(1, 'completed', 'success')
    new = run_row(2, 'completed', 'success')
    retry = dict(run_row(2), attempt=2)
    r = invoke(dict(runs=[green, new], lists=[[green], [green, new]], views=[green, retry]),
               'wait', '--sha', SHA, '--timeout-min', '5')
    assert r.returncode == 2
    assert 'ALL_GREEN' not in r.stdout


def test_failed_log_rejects_symlink_parent(tmp_path, monkeypatch, capsys):
    import sys
    sys.path.insert(0, str(ROOT / 'tools'))
    import hw_ci
    real = tmp_path / 'real'
    real.mkdir()
    linked = tmp_path / 'linked'
    linked.symlink_to(real, target_is_directory=True)
    gh = hw_ci.Gh('o/r')
    monkeypatch.setattr(gh, 'run', lambda args: 'ERROR failure')
    assert hw_ci.failed_log(gh, 1, linked / 'logs') is None
    assert 'refusing log write' in capsys.readouterr().err
    assert not (real / 'logs').exists()


def test_output_parent_swap_does_not_follow_symlink(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT / 'tools'))
    import hw_ci
    out = tmp_path / 'out'
    out.mkdir()
    victim = tmp_path / 'victim'
    victim.mkdir()
    (victim / '1.failed.txt').write_text('keep')
    original = os.open

    def swap(path, flags, mode=0o777, **kwargs):
        if Path(path).name == '1.failed.txt':
            out.rename(tmp_path / 'saved')
            out.symlink_to(victim, target_is_directory=True)
        return original(path, flags, mode, **kwargs)

    monkeypatch.setattr(hw_ci.os, 'open', swap)
    gh = hw_ci.Gh('o/r')
    monkeypatch.setattr(gh, 'run', lambda args: 'ERROR failure')
    hw_ci.failed_log(gh, 1, out)
    assert (victim / '1.failed.txt').read_text() == 'keep'


def test_failed_log_refuses_hardlinked_output(cli):
    invoke, _, _, tmp = cli
    out = tmp / 'out'
    out.mkdir()
    victim = tmp / 'victim'
    victim.write_text('keep')
    os.link(victim, out / '1.failed.txt')
    r = invoke(dict(runs=[run_row(1, 'completed', 'failure')]), 'status', '--sha', SHA)
    assert 'refusing log write' in r.stderr
    assert victim.read_text() == 'keep'


def test_existing_output_directory_is_private(cli):
    invoke, _, _, tmp = cli
    out = tmp / 'out'
    out.mkdir(mode=0o755)
    out.chmod(0o755)
    r = invoke(dict(runs=[run_row(1, 'completed', 'failure')]), 'status', '--sha', SHA)
    assert r.returncode == 1
    assert out.stat().st_mode & 0o777 == 0o700


def test_final_verdict_refreshes_not_due_targets(monkeypatch, tmp_path):
    import sys
    sys.path.insert(0, str(ROOT / 'tools'))
    import hw_ci
    clock = [0]
    monkeypatch.setattr(hw_ci, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(hw_ci, 'sleep', lambda seconds: clock.__setitem__(0, clock[0]+seconds))
    monkeypatch.setattr(hw_ci.Gh, 'budget', lambda *args: True)
    other = 'b' * 40

    def rows(gh, args):
        if args[:2] == ['run', 'list'] and '--workflow' in args:
            seconds = 225 if args[args.index('--workflow')+1] == 'a' else 300
            return [dict(createdAt='2026-01-01T00:00:00Z',
                         updatedAt=f'2026-01-01T00:{seconds//60:02}:{seconds%60:02}Z')]
        rid = (1 if args[args.index('--commit')+1] == SHA else 2) if '--commit' in args else int(args[2])
        done = clock[0] >= (180 if rid == 1 else 240)
        row = run_row(rid, 'completed' if done else 'in_progress', 'success' if done else '',
                      'a' if rid == 1 else 'b')
        if rid == 1 and clock[0] >= 200:
            row.update(status='in_progress', conclusion='', attempt=2)
        return [row] if args[1] == 'list' else row

    monkeypatch.setattr(hw_ci.Gh, 'json', rows)
    assert hw_ci.main(['wait', '--sha', SHA, '--sha', other, '--timeout-min', '5',
                       '--out', str(tmp_path / 'out')]) == 2


def test_failed_log_private_permissions(cli):
    invoke, _, _, tmp = cli
    r = invoke(dict(runs=[run_row(1, 'completed', 'failure')]), 'status', '--sha', SHA)
    assert r.returncode == 1
    assert (tmp / 'out').stat().st_mode & 0o777 == 0o700
    assert (tmp / 'out' / '1.failed.txt').stat().st_mode & 0o777 == 0o600


def call_log(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_ids_cached_and_exact_intervals(cli):
    invoke, calls, sleeps, _ = cli
    r = invoke(dict(runs=[run_row()], history=[dict(createdAt="2026-01-01T00:00:00Z",
               updatedAt="2026-01-01T00:10:00Z")]), 'wait', '--sha', SHA, '--timeout-min', '30')
    assert r.returncode == 2
    assert r.stdout.splitlines()[-1] == 'TIMEOUT'
    assert [float(s) for s in sleeps.read_text().splitlines()][:4] == [480, 180, 180, 300]
    lists = [t for t, a in call_log(calls) if '--commit' in a]
    assert len(lists) >= 2
    assert all(b-a >= 600 for a, b in zip(lists, lists[1:]))
    assert all(a[2] == '1' for _, a in call_log(calls) if a[:2] == ['run', 'view'])


def test_rate_limit_and_deadline(cli):
    invoke, calls, sleeps, _ = cli
    r = invoke(dict(runs=[run_row()], low_until=1001000), 'wait', '--sha', SHA, '--timeout-min', '1')
    assert r.returncode == 2
    assert sleeps.read_text().splitlines() == ['60.0']
    assert not any(a[0] == 'run' for _, a in call_log(calls))
    assert 'limit low, sleep until' in r.stderr


def test_rate_limit_resumes_only_after_reset(cli):
    invoke, calls, _, _ = cli
    r = invoke(dict(runs=[run_row(status='completed', conclusion='success')], low_until=1000130),
               'wait', '--sha', SHA)
    assert r.returncode == 0
    assert all(t >= 1000130 for t, a in call_log(calls) if a[0] == 'run')


def test_no_runs_rediscovered_until_found(cli):
    invoke, calls, _, _ = cli
    r = invoke(dict(runs=[run_row(status='completed', conclusion='success')], empty_lists=1),
               'wait', '--sha', SHA)
    assert r.returncode == 0
    assert sum('--commit' in a for _, a in call_log(calls)) == 3


def test_failure_logs_are_per_run_and_filtered(cli):
    invoke, _, _, tmp = cli
    r = invoke(dict(runs=[run_row(1, 'completed', 'failure'), run_row(2, 'completed', 'failure')],
                    log='noise\n' + '\n'.join(f'ERROR line {i}' for i in range(80))),
               'status', '--sha', SHA)
    assert r.returncode == 1
    assert r.stdout.splitlines()[-1] == 'FAILED 2'
    for rid in (1, 2):
        path = tmp / 'out' / f'{rid}.failed.txt'
        assert len(path.read_text().splitlines()) == 60
        assert 'noise' not in path.read_text()
        assert str(path) in r.stdout
    assert 'ERROR line' not in r.stdout


@pytest.mark.parametrize('conclusion,code', [('success', 0), ('cancelled', 1), ('timed_out', 1)])
def test_terminal_conclusions(cli, conclusion, code):
    invoke, _, _, _ = cli
    r = invoke(dict(runs=[run_row(status='completed', conclusion=conclusion)]), 'status', '--sha', SHA)
    assert r.returncode == code
    assert f' {conclusion} run=1 attempt=1 dur=600' in r.stdout
    assert r.stdout.splitlines()[-1] == ('ALL_GREEN' if code == 0 else 'FAILED 1')


def test_two_targets(cli):
    invoke, calls, _, _ = cli
    r = invoke(dict(runs=[run_row()], finish_at=1000240), 'wait', '--pr', '12', '--sha', SHA)
    assert r.returncode == 0
    assert 'pr=12 ci success' in r.stdout and f'sha={SHA[:12]} ci success' in r.stdout
    assert sum('--commit' in a for _, a in call_log(calls)) == 4


def test_403_log_unavailable(cli):
    invoke, _, _, tmp = cli
    r = invoke(dict(runs=[run_row(status='completed', conclusion='failure')], log403=True, reset=3600),
               'status', '--sha', SHA)
    assert r.returncode == 1
    assert r.stderr.splitlines() == ['log unavailable until 01:00']
    assert not (tmp / 'out' / '1.failed.txt').exists()


@pytest.mark.parametrize('error', ['gh log limited', 'gh command timed out', 'gh command failed'])
def test_failed_log_unavailable_without_exception(monkeypatch, tmp_path, capsys, error):
    import sys
    sys.path.insert(0, str(ROOT / 'tools'))
    import hw_ci
    gh = hw_ci.Gh('o/r')
    gh.reset = 3600

    def unavailable(args):
        raise hw_ci.CiError(error)

    monkeypatch.setattr(gh, 'run', unavailable)
    assert hw_ci.failed_log(gh, 1, tmp_path / 'out') is None
    assert capsys.readouterr().err.splitlines() == ['log unavailable until 01:00']
    assert not (tmp_path / 'out').exists()


def test_timeout_does_not_fetch_remote_failure_log(cli):
    invoke, calls, _, _ = cli
    r = invoke(dict(runs=[run_row(1, 'completed', 'failure'), run_row(2)], low_since=1000240),
               'wait', '--sha', SHA, '--timeout-min', '5')
    assert r.returncode == 2
    assert r.stdout.splitlines()[-1] == 'TIMEOUT'
    assert not any('--log-failed' in a for _, a in call_log(calls))
    assert sum(a[:2] == ['api', 'rate_limit'] for _, a in call_log(calls)) <= 3


@pytest.mark.parametrize('state', [dict(error=True), dict(bad_json=True)])
def test_gh_errors_no_traceback(cli, state):
    r = cli[0](state, 'status', '--sha', SHA)
    assert r.returncode == 3
    assert 'Traceback' not in r.stderr


@pytest.mark.parametrize('args', [('--sha', 'short'), ('--pr', '0'), ('--timeout-min', '-1', '--sha', SHA),
                                  ('--pr', 'oops'), ('--repo', '-bad', '--sha', SHA)])
def test_bad_arguments(cli, args):
    r = cli[0]({}, 'status', *args)
    assert r.returncode == 3
    assert 'Traceback' not in r.stderr


def test_wait_without_pr_prints_the_reason(cli):
    # `wait 860` без --pr: причина от argparse, а не только имя класса (#866, п.4).
    r = cli[0]({}, 'wait', '860')
    assert r.returncode == 3
    assert 'hw-ci error: unrecognized arguments: 860' in r.stderr
    r = cli[0]({}, 'wait')
    assert r.returncode == 3
    assert 'hw-ci error: at least one --pr or --sha is required' in r.stderr


def test_runtime_ci_error_still_prints_class_name_only(cli):
    # Намеренно: прочие CiError печатаются только именем класса.
    r = cli[0](dict(error=True), 'status', '--sha', SHA)
    assert r.returncode == 3
    assert r.stderr.strip() == 'hw-ci error: CiError'


# --- бюджет запросов GitHub: общая доля на час (наряд load-plan, п.3) ------------


def test_share_exhausted_sleeps_until_window_reset(cli, tmp_path):
    invoke, calls, sleeps, _ = cli
    window = 1000000 // 3600
    (tmp_path / 'budget.json').write_text(json.dumps(
        {'schema': 1, 'window': window, 'used': 1500, 'limit': 1500}))
    r = invoke(dict(runs=[run_row()]), 'wait', '--sha', SHA, '--timeout-min', '30')
    assert r.returncode == 2
    assert float(sleeps.read_text().splitlines()[0]) == 800.0
    times = [t for t, a in call_log(calls)]
    assert times and min(times) >= (window + 1) * 3600
    assert 'gh budget' in r.stderr
    budget = json.loads((tmp_path / 'budget.json').read_text())
    assert budget['window'] == window + 1 and budget['used'] >= 1


def test_share_is_configurable_and_blocks_request_when_exhausted(cli, tmp_path, monkeypatch):
    invoke, calls, _, _ = cli
    monkeypatch.setenv('HW_CI_GH_BUDGET', '2')
    window = 1000000 // 3600
    (tmp_path / 'budget.json').write_text(json.dumps(
        {'schema': 1, 'window': window, 'used': 2, 'limit': 2}))
    r = invoke(dict(runs=[run_row('completed', 'success')]), 'status', '--sha', SHA)
    assert r.returncode == 3
    assert 'gh budget' in r.stderr
    assert not calls.exists()


def test_every_request_takes_a_unit_from_shared_file(cli, tmp_path, monkeypatch):
    invoke, _, _, _ = cli
    monkeypatch.setenv('HW_CI_GH_BUDGET', '7')
    r = invoke(dict(runs=[run_row(1, 'completed', 'failure')]), 'status', '--sha', SHA)
    assert r.returncode == 1
    budget = json.loads((tmp_path / 'budget.json').read_text())
    assert budget['used'] == 3 and budget['limit'] == 7
    assert budget['window'] == 1000000 // 3600


def test_budget_file_lock_serializes_concurrent_takers(tmp_path):
    """Замок файла бюджета исключительный: параллельные взятия не теряют
    единицы и не превышают долю (замечание проверяющего)."""
    import sys
    import threading
    import time as wall
    sys.path.insert(0, str(ROOT / 'tools'))
    import hw_ci
    share, per_taker = 20, 10
    path = tmp_path / 'budget.json'

    def taker():
        budget = hw_ci.GhBudget(path, share, lambda: 1000000.0, lambda s: None)
        plain_write = budget._write

        def slow_write(state):
            wall.sleep(0.01)  # без исключительного замка окно чтение-запись видно конкуренту
            plain_write(state)

        budget._write = slow_write
        return sum(1 for _ in range(per_taker) if budget.take(None))

    results = [None, None]
    threads = [threading.Thread(target=lambda slot=i: results.__setitem__(slot, taker()))
               for i in (0, 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert results == [per_taker, per_taker]
    state = json.loads(path.read_text())
    assert state['used'] == 2 * per_taker
    assert state['used'] <= share
