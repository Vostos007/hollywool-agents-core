#!/usr/bin/env python3
"""Run an isolated real-backend drain check; never use an existing plugin data directory."""
import argparse
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import tempfile
import time


def descendants(root, rows):
    """Return distinct descendants from (pid, ppid) rows, even with cycles."""
    children = {}
    for pid, ppid in rows:
        children.setdefault(ppid, []).append(pid)
    seen = {root}
    todo = [root]
    while todo:
        for pid in children.get(todo.pop(), ()):
            if pid not in seen:
                seen.add(pid)
                todo.append(pid)
    seen.remove(root)
    return seen


def process_table():
    rows = []
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / 'stat').read_text()
            fields = stat[stat.rfind(')') + 2:].split()
            if fields[0] != 'Z':
                rows.append((int(entry.name), int(fields[1]), int(fields[19])))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return rows


def descendant_identities(root, rows):
    pids = descendants(root, [(pid, ppid) for pid, ppid, _ in rows])
    return {(pid, starttime) for pid, _, starttime in rows if pid in pids}


def check_settled(baseline, current, broker_alive):
    if not broker_alive:
        return 'failed', 'broker exited'
    if not baseline <= current:
        return 'failed', 'baseline app-server processes exited or changed identity'
    if current != baseline:
        return 'wait', ''
    return 'ok', ''


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('must be positive')
    return number


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plugin', required=True, type=Path)
    parser.add_argument('--tasks', type=positive_int, default=5)
    parser.add_argument('--settle', type=positive_int, default=10)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    plugin = args.plugin.resolve(strict=True)
    script = plugin / 'scripts/codex-companion.mjs'
    module = (plugin / 'scripts/lib/app-server.mjs').as_uri()
    pid = None
    pidfd = None
    owned = set()
    with tempfile.TemporaryDirectory(prefix='thread-unload-check-') as temp:
        root = Path(temp)
        cwd = root / 'repo'
        cwd.mkdir()
        data = root / 'data'
        data.mkdir()
        env = os.environ.copy()
        env['CLAUDE_PLUGIN_DATA'] = str(data)
        env['TMPDIR'] = str(root)
        for key in ('CODEX_COMPANION_APP_SERVER_ENDPOINT', 'CODEX_COMPANION_APP_SERVER_PID_FILE',
                    'CODEX_COMPANION_APP_SERVER_LOG_FILE'):
            env.pop(key, None)
        env['HW_CODEX_THREAD_UNLOAD_DELAY_SEC'] = '0'
        env['HW_CODEX_BROKER_IDLE_SEC'] = '0'
        subprocess.run(['git', 'init', '-q', str(cwd)], check=True)
        # Initialize a broker without ever creating a thread; this is the baseline.
        init = f'import {{CodexAppServerClient}} from {json.dumps(module)}; const c = await CodexAppServerClient.connect(process.cwd()); await c.close();'
        try:
            subprocess.run(['node', '--input-type=module', '-e', init], cwd=cwd, env=env, check=True, timeout=60)
            sessions = list(data.rglob('broker.json'))
            if len(sessions) != 1:
                raise RuntimeError('expected exactly one owned broker.json')
            pid = json.loads(sessions[0].read_text())['pid']
            pidfd = os.pidfd_open(pid)
            if os.getpgid(pid) != pid:
                raise RuntimeError('owned broker is not its process group leader')
            baseline = descendant_identities(pid, process_table())
            owned.update(p for p, _ in baseline)
            if not baseline or select.select([pidfd], [], [], 0)[0]:
                raise RuntimeError('broker has no live app-server; cannot establish baseline')
            print(f'baseline: {len(baseline)}', flush=True)
            ok = True
            for index in range(1, args.tasks + 1):
                subprocess.run(['node', str(script), 'task', 'Reply with the single word ok. Do not run tools.'], cwd=cwd, env=env, check=True, timeout=300)
                deadline = time.monotonic() + args.settle
                while True:
                    current = descendant_identities(pid, process_table())
                    owned.update(p for p, _ in current)
                    state, reason = check_settled(baseline, current, not select.select([pidfd], [], [], 0)[0])
                    if state != 'wait' or time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
                print(f'task {index}: {len(current)} descendants (baseline {len(baseline)}): {state} {reason}', flush=True)
                if state == 'failed':
                    return 1
                ok &= state == 'ok'
            return 0 if ok else 1
        finally:
            if pidfd is None:
                sessions = list(data.rglob('broker.json'))
                if len(sessions) == 1:
                    pid = json.loads(sessions[0].read_text())['pid']
                    try:
                        pidfd = os.pidfd_open(pid)
                    except ProcessLookupError:
                        pass
            if pidfd is not None:
                # pidfd pins the leader identity while checking the group and signalling.
                if not select.select([pidfd], [], [], 0)[0]:
                    if os.getpgid(pid) != pid:
                        raise RuntimeError('broker process group changed; no signal sent')
                    os.killpg(pid, signal.SIGTERM)
                deadline = time.monotonic() + 10
                while not select.select([pidfd], [], [], 0)[0] and time.monotonic() < deadline:
                    time.sleep(0.1)
                if not select.select([pidfd], [], [], 0)[0]:
                    raise RuntimeError('owned broker did not exit')
                os.close(pidfd)
                live = {p for p, _, _ in process_table()}
                if owned & live:
                    raise RuntimeError('owned descendants still present after shutdown')


if __name__ == '__main__':
    raise SystemExit(main())
