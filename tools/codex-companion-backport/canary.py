#!/usr/bin/env python3
"""Auth-free local lifecycle canary. Starts only owned broker/Codex/sentinel processes."""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time


SENTINEL = r'''
import json, os, signal, sys
events = sys.argv[1]
def event(kind):
    with open(events, "a") as f:
        f.write(json.dumps({"event": kind, "pid": os.getpid()}) + "\n")
def stop(signum, frame):
    event("signal:" + str(signum))
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
event("started")
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg.get("method")
    if method == "initialize":
        result = {"protocolVersion": msg["params"]["protocolVersion"],
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "hw-lifecycle-sentinel", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": []}
    elif method == "ping":
        result = {}
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                          "error": {"code": -32601, "message": "unsupported"}}), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
    if method == "tools/list":
        event("tools-listed")
event("stdin-closed")
'''

ANSWER = "HW_CANARY_RESULT_PRESERVED"


class MockProvider:
    """Official Responses SSE contract, served only over loopback; no real model."""
    def __init__(self, hold):
        self.started = threading.Event()
        self.release = threading.Event()
        self.completed = threading.Event()
        self.requests = 0
        if not hold:
            self.release.set()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.path != "/v1/responses" or self.headers.get("Authorization"):
                    self.send_error(400)
                    return
                owner.requests += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()

                def event(payload):
                    self.wfile.write(("event: " + payload["type"] + "\ndata: " + json.dumps(payload) + "\n\n").encode())
                    self.wfile.flush()

                event({"type": "response.created", "response": {"id": "hw-response"}})
                owner.started.set()
                if not owner.release.wait(240):
                    return
                event({"type": "response.output_item.done", "item": {"type": "message", "role": "assistant",
                       "id": "hw-message", "content": [{"type": "output_text", "text": ANSWER}]}})
                event({"type": "response.completed", "response": {"id": "hw-response",
                       "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}}})
                owner.completed.set()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def identity(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        return int(stat[1]), stat[19], stat[0]  # parent, start ticks, process state
    except (OSError, ValueError, IndexError):
        return None


def live(pid, ticks):
    current = identity(pid)
    return current is not None and current[1] == ticks and current[2] != "Z"


def kill_owned(pid, ticks):
    # pidfd makes the check/signal safe even if a PID exits and is reused.
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    try:
        if live(pid, ticks):
            try:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            except ProcessLookupError:
                pass
    finally:
        os.close(fd)


def descendants(root, root_ticks):
    if not live(root, root_ticks):
        return {}
    all_pids = {int(p.name): identity(int(p.name)) for p in Path("/proc").iterdir() if p.name.isdigit()}
    if not all_pids.get(root) or all_pids[root][1] != root_ticks or not live(root, root_ticks):
        return {}
    owned = {root}
    while True:
        extra = {pid for pid, stat in all_pids.items() if stat and stat[0] in owned}
        if extra <= owned:
            break
        owned |= extra
    return {pid: all_pids[pid][1] for pid in owned if all_pids.get(pid)}


class Client:
    def __init__(self, endpoint):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(20)
        self.sock.connect(str(endpoint))
        self.stream = self.sock.makefile("rwb", buffering=0)
        self.next_id = 0
        self.request("initialize", {})

    def request(self, method, params):
        self.next_id += 1
        self.stream.write((json.dumps({"id": self.next_id, "method": method, "params": params}) + "\n").encode())
        while True:
            line = self.stream.readline()
            if not line:
                raise RuntimeError("broker closed before reply")
            reply = json.loads(line)
            if reply.get("id") == self.next_id:
                if "error" in reply:
                    raise RuntimeError(reply["error"])
                return reply["result"]

    def close(self):
        self.stream.close()
        self.sock.close()


def wait_for(predicate, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


def run(args):
    root = Path(tempfile.mkdtemp(prefix="hw-companion-canary-", dir="/tmp"))
    result = {"mode": args.mode, "root": str(root), "external_model_turns": 0, "credentials_copied": False}
    result["broker_sha256"] = hashlib.sha256((args.plugin_root / "scripts/app-server-broker.mjs").read_bytes()).hexdigest()
    clients = []
    broker = None
    owned = {}
    broker_ticks = None
    provider = None
    try:
        for name in ["home", "codex", "tmp", "work"]:
            (root / name).mkdir()
        sentinel = root / "sentinel.py"
        sentinel.write_text(SENTINEL)
        events = root / "events.jsonl"
        provider = MockProvider(args.active_turn_hold_seconds)
        (root / "codex/config.toml").write_text(
            'model = "mock-model"\nmodel_provider = "mock_provider"\n'
            '[model_providers.mock_provider]\nname = "Local canary"\n'
            'base_url = "http://127.0.0.1:' + str(provider.server.server_port) + '/v1"\n'
            'wire_api = "responses"\nrequest_max_retries = 0\nstream_max_retries = 0\n'
            '[mcp_servers.hw_lifecycle_sentinel]\nrequired = true\ncommand = ' + json.dumps(sys.executable) +
            '\nargs = ' + json.dumps(["-u", str(sentinel), str(events)]) + '\n')
        # Explicit allowlist; no inherited API keys, user homes, or plugin state.
        node = shutil.which("node")
        if not node:
            raise RuntimeError("node is required")
        env = {"PATH": os.pathsep.join([str(args.codex_bin.absolute().parent), str(Path(node).parent), os.defpath]),
               "HOME": str(root / "home"), "CODEX_HOME": str(root / "codex"),
               "TMPDIR": str(root / "tmp"), "LANG": "C.UTF-8"}
        version = subprocess.check_output([str(args.codex_bin), "--version"], env=env, text=True).strip()
        result["codex_version"] = version
        if version != "codex-cli 0.162.0":
            raise RuntimeError(f"expected codex-cli 0.162.0, got {version}")
        endpoint = root / "broker.sock"
        with (root / "broker.log").open("wb") as log:
            broker = subprocess.Popen([node, str(args.plugin_root / "scripts/app-server-broker.mjs"),
                                       "serve", "--endpoint", "unix:" + str(endpoint), "--cwd", str(root / "work")],
                                      env=env, stdout=log, stderr=log)
            broker_identity = identity(broker.pid)
            if broker_identity is None:
                raise RuntimeError("broker exited before identity capture")
            broker_ticks = broker_identity[1]
            if not wait_for(endpoint.exists, 20):
                raise RuntimeError("broker did not listen")
            client = Client(endpoint)
            clients.append(client)
            # Pathless ephemeral threads cannot be resumed by ID in Codex 0.162.0.
            with_turn = bool(args.shared_hold_seconds or args.active_turn_hold_seconds)
            thread = client.request("thread/start", {"cwd": str(root / "work"), "ephemeral": not with_turn,
                                                     "approvalPolicy": "never", "sandbox": "read-only"})["thread"]
            result["thread_id"] = thread["id"]
            def read_events():
                try:
                    return [json.loads(line) for line in events.read_text().splitlines()]
                except (OSError, ValueError):
                    return []
            if not wait_for(lambda: any(row["event"] == "tools-listed" for row in read_events()), 20):
                raise RuntimeError("sentinel MCP handshake/tools-list did not finish")
            event_rows = read_events()
            sentinel_pid = next(row["pid"] for row in event_rows if row["event"] == "started")
            owned = descendants(broker.pid, broker_ticks)
            if sentinel_pid not in owned:
                raise RuntimeError("sentinel not in owned broker tree")
            ticks = owned[sentinel_pid]
            if not live(sentinel_pid, ticks):
                raise RuntimeError("sentinel died before downstream close")
            result["sentinel_pid"] = sentinel_pid
            if with_turn:
                client.request("turn/start", {"threadId": thread["id"],
                                               "input": [{"type": "text", "text": "Return the local canary marker."}]})
                if not provider.started.wait(20):
                    raise RuntimeError("local mock response request never started")
                if args.active_turn_hold_seconds:
                    client.close()
                    clients.remove(client)
                    if wait_for(lambda: not live(sentinel_pid, ticks), args.active_turn_hold_seconds):
                        raise RuntimeError("MCP unloaded while an unsubscribed turn was active")
                    result["active_preserved_without_subscribers_seconds"] = args.active_turn_hold_seconds
                    provider.release.set()
                    rollout = Path(thread["path"])
                    if not rollout.resolve().is_relative_to(root / "codex"):
                        raise RuntimeError("rollout escaped isolated CODEX_HOME")
                    def completion_persisted():
                        try:
                            rows = [json.loads(line) for line in rollout.read_text().splitlines()]
                        except (OSError, ValueError):
                            return False
                        return any(row.get("payload", {}).get("type") == "task_complete"
                                   and row["payload"].get("last_agent_message") == ANSWER for row in rows)
                    if not wait_for(completion_persisted, 20):
                        raise RuntimeError("turn did not persist its result without downstream subscribers")
                    result["result_persisted_before_reacquire"] = True
                    client = Client(endpoint)
                    clients.append(client)
                    client.request("thread/resume", {"threadId": thread["id"]})
                if not provider.completed.wait(20):
                    raise RuntimeError("mock response did not complete")
                def result_saved():
                    reply = client.request("thread/read", {"threadId": thread["id"], "includeTurns": True})
                    turns = reply["thread"]["turns"]
                    return any(turn.get("status") == "completed" and ANSWER in json.dumps(turn) for turn in turns)
                if not wait_for(result_saved, 20):
                    raise RuntimeError("completed turn/result not preserved")
                result["completed_result_preserved"] = True
            if args.shared_hold_seconds:
                other = Client(endpoint)
                clients.append(other)
                other.request("thread/resume", {"threadId": thread["id"]})
                client.close()
                clients.remove(client)
                if wait_for(lambda: not live(sentinel_pid, ticks), args.shared_hold_seconds):
                    raise RuntimeError("shared thread unloaded while second owner held it")
                result["shared_preserved_seconds"] = args.shared_hold_seconds
                client = other
            closed_at = time.monotonic()
            if not live(sentinel_pid, ticks):
                raise RuntimeError("sentinel died before final owner release")
            client.close()
            clients.remove(client)
            exited = wait_for(lambda: not live(sentinel_pid, ticks), args.watch_seconds)
            result["natural_exit"] = exited
            result["after_close_seconds"] = round(time.monotonic() - closed_at, 3)
            if exited != (args.mode == "patched"):
                raise RuntimeError("natural-exit observation disagrees with expected mode")
            probe = Client(endpoint)
            clients.append(probe)
            result["broker_responsive_after_watch"] = True
            # Probe only after observing natural lifetime: cannot cause that exit.
            result["subscription_probe"] = probe.request("thread/unsubscribe", {"threadId": thread["id"]})
            expected_status = "notLoaded" if args.mode == "patched" else "unsubscribed"
            if result["subscription_probe"].get("status") != expected_status:
                raise RuntimeError(f"expected subscription probe {expected_status}")
            result["passed"] = True
    except BaseException as error:
        result["passed"] = False
        result["error"] = str(error)
    finally:
        for client in clients:
            client.close()
        if broker is not None:
            if broker_ticks is not None:
                owned.update(descendants(broker.pid, broker_ticks))
            if broker.poll() is None:
                broker.terminate()
            try:
                broker.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            # Only identities discovered under the process we created; never PGID/pattern kills.
            for pid, ticks in owned.items():
                if live(pid, ticks):
                    kill_owned(pid, ticks)
            broker.wait(timeout=5)
            wait_for(lambda: not any(live(pid, ticks) for pid, ticks in owned.items()), 5)
        if provider is not None:
            result["local_mock_requests"] = provider.requests
            provider.close()
        result["owned_live_after_cleanup"] = [pid for pid, ticks in owned.items() if live(pid, ticks)]
        if result["owned_live_after_cleanup"]:
            result["passed"] = False
        (root / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin-root", required=True, type=Path)
    parser.add_argument("--codex-bin", required=True, type=Path)
    parser.add_argument("--mode", choices=["control", "patched"], required=True)
    parser.add_argument("--watch-seconds", type=int, default=90)
    parser.add_argument("--shared-hold-seconds", type=int, default=0)
    parser.add_argument("--active-turn-hold-seconds", type=int, default=0)
    args = parser.parse_args()
    if args.watch_seconds < 75 or args.shared_hold_seconds < 0 or args.active_turn_hold_seconds < 0:
        parser.error("watch must be >=75 seconds and hold durations nonnegative")
    if any(0 < duration < 65 for duration in [args.shared_hold_seconds, args.active_turn_hold_seconds]):
        parser.error("nonzero hold durations must exceed the default 60-second unload delay (>=65)")
    if args.codex_bin.name != "codex":
        parser.error("codex-bin must be named codex, as used by the broker PATH lookup")
    outcome = run(args)
    print(json.dumps(outcome, indent=2))
    sys.exit(0 if outcome["passed"] else 1)
