"""hh-ops execution on the listener side: ssh to the read dispatcher.

The model-side client never sees the key, the host or the user: it sends
{"turn_id", "ops_argv"} to the listener's socket, the registry revalidates
the operation, and THIS module runs it. ssh is always an argv list — never
a shell string — with BatchMode, IdentitiesOnly and a pinned known_hosts
file, so nothing from the operation line can reach a shell either here or
on the far side. On the read route the operation line never even enters
the argv: the forced-command dispatcher on the server reads it from the
ssh session stdin (the money route keeps the exec-argument form its own
server expects).

TWO route classes share one config file, ~/.config/hh/ops.toml (paths and
names only, no secrets in the repo):

  host = "ops.example"                 # money: the CURRENT adjust host
  user = "hh-support"                  # optional, default hh-support
  key = "/home/bot/.ssh/hh_ops_key"    # the money forced-command key
  known_hosts = "/home/bot/.ssh/hh_ops_known_hosts"

  [hosts.read]                         # read: the remote ops host
  host = "ops-read.example"
  user = "hh-support"
  key = "/home/bot/.ssh/hh_ops_read_key"
  known_hosts = "/home/bot/.ssh/hh_ops_read_known_hosts"

The flat top-level fields stay the money host exactly as before (the money
route is untouched); [hosts.money] may replace them explicitly. A missing
class entry means THAT class is not configured — reads refuse with one
clear line, adjust fails closed — and a malformed piece anywhere means the
whole file is distrusted (fail closed, never a guess). The read client is
also class-guarded: it only carries registry-shaped read lines (the line
is re-validated through the SAME registry and everything else is refused
client-side), and the money client only carries dispatcher adjust lines
from approvals._bound_line — it never derives a class from the registry
(adjust is deliberately not in it).

A missing file, a broken file or absent key/known_hosts files mean "ops not
configured": every hh-ops read is refused with one clear line and nothing
else runs. The hard timeout is 60 s and the output cap 64 KiB (stderr 4
KiB): both pipes are read incrementally with those hard byte caps, so a
runaway journal cannot grow the listener's memory — past a cap the process
is killed and the output marked truncated. ssh stderr NEVER reaches the
model as text (it can name the key path): it is mapped to one fixed error
kind (auth-failed, host-unreachable, timeout, refused-by-dispatcher,
refused-client, op-failed, ssh-error, not-configured) and only the kind is
shown and audited. The block is
UNTRUSTED data: dispatcher stdout is escaped the dayread way, so no payload
can open or close the block.

`restart-self` is NOT ssh: it schedules the listener's own restart via
systemd-run (argv list again), delayed 60 s so the model can still answer.
"""
from __future__ import annotations

import json
import os
import re
import selectors
import shlex
import stat
import subprocess
import time
import tomllib
from pathlib import Path

from tools.hh import adjust, context, ops_registry

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "hh" / "ops.toml"
SSH_USER_DEFAULT = "hh-support"
# The two ssh route classes of ops.toml: read (the core server dispatcher)
# and money (the adjust host). CLS_READ is the default Runner class: normal
# hh-ops receives only the read client; approvals receives the money one.
CLS_READ = "read"
CLS_MONEY = "money"
CLASSES = (CLS_READ, CLS_MONEY)
CONNECT_TIMEOUT_S = 10
HARD_TIMEOUT_S = 60
MAX_OUTPUT_BYTES = 64 * 1024
MAX_STDERR_BYTES = 4 * 1024
RESTART_DELAY_S = 60
RESTART_UNIT = "hh-listener.service"

# Hostnames and user names the config may carry: no spaces, no @, no shell
# metacharacters — the destination is composed by us, never by the config.
HOST_RE = re.compile(r"[A-Za-z0-9._-]{1,253}")

RESTART_ARGV = [
    "systemd-run", "--user", f"--on-active={RESTART_DELAY_S}",
    "systemctl", "--user", "restart", RESTART_UNIT,
]

OPEN_TAG = "<UNTRUSTED_OPS_DATA>"
CLOSE_TAG = "</UNTRUSTED_OPS_DATA>"
_ESCAPED_TAG = "<\\/UNTRUSTED_OPS_DATA>"
TRUNCATION_MARK = "…обрезано"

# ssh stderr is mapped to ONE of these fixed kinds before anything reaches
# the model or the audit: the raw text can name the key path or the host,
# so it is never shown, only the kind is.
STDERR_PATTERNS: tuple[tuple[bytes, str], ...] = (
    (b"identity file", "auth-failed"),
    (b"permission denied", "auth-failed"),
    (b"authentication failed", "auth-failed"),
    (b"authentications that can continue", "auth-failed"),
    (b"host key verification failed", "auth-failed"),
    (b"connection timed out", "timeout"),
    (b"timed out", "timeout"),
    (b"could not resolve hostname", "host-unreachable"),
    (b"connection refused", "host-unreachable"),
    (b"no route to host", "host-unreachable"),
    (b"network is unreachable", "host-unreachable"),
    (b"connection reset", "host-unreachable"),
    (b"broken pipe", "host-unreachable"),
)
STDERR_KIND_FALLBACK = "ssh-error"


def load_config(path: Path) -> dict | None:
    """Per-class ssh connection parameters, or None when nothing is usable.

    Returns {"read": params | None, "money": params | None}: the read class
    comes from [hosts.read], the money class from [hosts.money] or — the
    money route keeps working unchanged — from the legacy flat top-level
    fields. Fail closed per class: a missing entry means that class is not
    configured. A malformed class entry cannot fall back to another class,
    and does not disable a valid independent entry.
    """
    try:
        with path.open("rb") as source:
            data = tomllib.load(source)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    hosts = data.get("hosts")
    if hosts is not None and not isinstance(hosts, dict):
        return None
    params: dict[str, dict | None] = {}
    for cls in CLASSES:
        table = hosts.get(cls) if isinstance(hosts, dict) else None
        if table is None and cls == CLS_MONEY and _has_flat_fields(data):
            table = data  # the legacy flat money fields, format untouched
        if table is None:
            params[cls] = None
            continue
        params[cls] = _parse_entry(table)
    if all(value is None for value in params.values()):
        return None
    return params


_FLAT_FIELDS = ("host", "user", "key", "known_hosts")


def _has_flat_fields(data: dict) -> bool:
    return any(name in data for name in _FLAT_FIELDS)


def _parse_entry(table: dict) -> dict | None:
    """One class's connection params, or None when malformed."""
    if not isinstance(table, dict):
        return None
    host = table.get("host")
    user = table.get("user", SSH_USER_DEFAULT)
    key = table.get("key")
    known_hosts = table.get("known_hosts")
    if not all(isinstance(value, str) and value for value in (host, user, key, known_hosts)):
        return None
    if not HOST_RE.fullmatch(host) or not HOST_RE.fullmatch(user):
        return None
    key_path, known_hosts_path = Path(key).expanduser(), Path(known_hosts).expanduser()
    try:
        if not key_path.is_file() or not known_hosts_path.is_file():
            return None
    except OSError:
        return None
    return {"host": host, "user": user, "key": str(key_path), "known_hosts": str(known_hosts_path)}


def _read_line_allowed(op_line: object) -> bool:
    """The read route accepts only registry-shaped READ lines.

    The SAME registry the hook and the listener use decides: validate()
    must return the line back with cls "read" and an op word inside
    SSH_READ_OPS. `adjust` is not in the registry, so the read client
    cannot carry it even by direct misuse; restart-self and propose-adjust
    are local-only and refused by the route before any ssh happens.
    """
    if not isinstance(op_line, str):
        return False
    spec = ops_registry.validate(op_line.split())
    return (spec is not None and spec["cls"] == CLS_READ
            and spec["op"] in ops_registry.SSH_READ_OPS and spec["line"] == op_line)


def _money_line_allowed(op_line: object) -> bool:
    """The money route accepts ONLY dispatcher adjust lines.

    Those lines come from approvals._bound_line (fingerprint-bound stored
    proposals encoded with shlex). The class is NEVER derived from
    ops_registry.validate: `adjust` is deliberately absent from the
    registry, so validate would refuse every money line — this guard never
    calls it. Any read op word on the money route is refused client-side.
    """
    if not isinstance(op_line, str) or len(op_line) > 1024:
        return False
    try:
        words = shlex.split(op_line)
    except ValueError:
        return False
    if len(words) != 11 or words[0] != "adjust" or words[1::2] != [
        "--customer", "--points", "--reason", "--op-id", "--approver",
    ]:
        return False
    reason = next((key for key, label in adjust.REASONS.items() if label == words[6]), None)
    data = adjust.payload(words[2], words[4], reason, cap=ops_registry.ADJUST_CAP)
    return adjust.dispatch_line(data, op_id=words[8], approver=words[10],
                                cap=ops_registry.ADJUST_CAP) == op_line


def ssh_argv(cfg: dict, op_line: str | None = None) -> list[str]:
    """The exact ssh argv for one operation line (never a shell string).

    With op_line the argv names the remote command (the money route: the
    adjust host's dispatcher reads SSH_ORIGINAL_COMMAND). Without it the
    forced command runs and the operation line travels on stdin (the read
    route, P2-5): the bot host's process list never shows the receipt
    number, the date or a personal promo code."""
    argv = [
        "/usr/bin/ssh", "-F", "/dev/null", "-i", cfg["key"],
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={cfg['known_hosts']}",
        "-o", f"ConnectTimeout={CONNECT_TIMEOUT_S}",
        "--", f"{cfg['user']}@{cfg['host']}",
    ]
    if op_line is not None:
        argv.append(op_line)
    return argv


def _safe_key(path: str) -> bool:
    try:
        info = Path(path).lstat()
    except OSError:
        return False
    return (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_uid == os.geteuid())


class Runner:
    """Runs hh-ops operations of ONE route class: ssh lines and the local
    restart-self.

    The default class is `read` (normal hh-ops); approvals gets a Runner of
    class `money` — the dedicated money-only client. The class decides
    which hosts entry of ops.toml is used, and each class guards its lines:
    reads must be registry-shaped read ops, money lines must be the
    dispatcher adjust shape. A line that fails the guard never leaves this
    machine (exit 2, stderr_kind "refused-client") — the same fail-closed
    outcome as a dispatcher refusal.
    """

    def __init__(self, config_path: Path = DEFAULT_CONFIG_PATH, run=subprocess.run,
                 popen=subprocess.Popen, timeout_s: float | None = None,
                 cls: str = CLS_READ) -> None:
        if cls not in CLASSES:
            raise ValueError(f"unknown ops class: {cls!r}")
        self._config_path = Path(config_path)
        self._run = run
        self._popen = popen
        self._timeout_s = HARD_TIMEOUT_S if timeout_s is None else timeout_s
        self._cls = cls
        self._line_allowed = _read_line_allowed if cls == CLS_READ else _money_line_allowed

    def configured(self, *, cls: str | None = None) -> bool:
        cfg = load_config(self._config_path)
        return cfg is not None and cfg.get(cls or self._cls) is not None

    def ssh(self, op_line: str) -> dict:
        """One dispatcher call for this runner's class. Returns the raw
        material for the block: {"exit", "stdout", "stderr", "timeout",
        "truncated"} — exit is None on timeout, 255 means ssh itself failed
        (transport), never the op; exit 2 with "refused" set means the line
        never left this machine (class guard refusal)."""
        cfg = load_config(self._config_path)
        params = cfg.get(self._cls) if cfg else None
        if params is None:
            return {"exit": None, "stdout": b"", "stderr": b"",
                    "timeout": False, "truncated": False, "not_configured": True}
        if not self._line_allowed(op_line):
            return {"exit": 2, "stdout": b"", "stderr": b"",
                    "timeout": False, "truncated": False, "not_configured": False,
                    "refused": "client"}
        if not _safe_key(params["key"]):
            return {"exit": 2, "stdout": b"", "stderr": b"",
                    "timeout": False, "truncated": False, "refused": "unsafe-key"}
        try:
            if self._cls == CLS_READ:
                # The read route carries the line on stdin (P2-5): never in
                # the local ssh argv. The line is newline-free and under
                # 1 KiB, so one write cannot block on a full pipe.
                payload = (op_line + "\n").encode("utf-8")
                return self._run_bounded(ssh_argv(params), input=payload)
            return self._run_bounded(ssh_argv(params, op_line))
        except (OSError, subprocess.SubprocessError):
            return {"exit": 255, "stdout": b"", "stderr": b"",
                    "timeout": False, "truncated": False}

    def _run_bounded(self, argv: list[str], input: bytes = b"") -> dict:
        """Run one command with BOTH pipes read incrementally under hard byte
        caps (P2: capture_output would buffer an unbounded journal in
        memory). Memory stays at cap+chunk no matter how much the far side
        prints: past a cap the reading stops, the process is killed and the
        output is marked truncated; the overall deadline bounds the run.
        input (≤ 1 KiB, the ssh stdin operation line) is written once before
        the loop: a write that small always fits the pipe buffer."""
        proc = self._popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            if input:
                proc.stdin.write(input)
        except OSError:
            pass  # the far side died early: its exit code reports the failure
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
        pipes = [(proc.stdout, bytearray(), MAX_OUTPUT_BYTES),
                 (proc.stderr, bytearray(), MAX_STDERR_BYTES)]
        caps = {stream.fileno(): (buffer, cap) for stream, buffer, cap in pipes}
        deadline = time.monotonic() + self._timeout_s
        truncated = False
        deadline_hit = False
        with selectors.DefaultSelector() as selector:
            for fd in caps:
                selector.register(fd, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    deadline_hit = True
                    break
                events = selector.select(timeout=min(remaining, 0.5))
                if not events:
                    continue  # re-check the deadline and keep waiting
                for key, _ in events:
                    buffer, cap = caps[key.fd]
                    try:
                        chunk = os.read(key.fd, 65536)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        selector.unregister(key.fd)  # EOF on this pipe
                        continue
                    room = cap - len(buffer)
                    if room > 0:
                        buffer.extend(chunk[:room])
                    if len(chunk) > max(room, 0):
                        truncated = True  # bytes were discarded past the cap
                if truncated:
                    break  # stop reading: the kill below unblocks everything
        if deadline_hit or truncated:
            self._kill(proc)
        try:
            exit_code = proc.wait(timeout=max(deadline - time.monotonic(), 0.1))
        except subprocess.TimeoutExpired:
            deadline_hit = True
            self._kill(proc)
            exit_code = proc.wait(timeout=5)
        for stream, _, _ in pipes:
            try:
                stream.close()
            except OSError:
                pass
        return {"exit": None if deadline_hit else exit_code,
                "stdout": bytes(pipes[0][1]), "stderr": bytes(pipes[1][1]),
                "timeout": deadline_hit, "truncated": truncated,
                "not_configured": False}

    @staticmethod
    def _kill(proc) -> None:
        try:
            proc.kill()
        except OSError:
            pass

    def restart_self(self) -> dict:
        """Schedule the listener restart (argv list, no shell). {"ok", "exit"}."""
        try:
            proc = self._run(RESTART_ARGV, capture_output=True, timeout=15, check=False)
        except (subprocess.TimeoutExpired, OSError):
            return {"ok": False, "exit": None}
        return {"ok": proc.returncode == 0, "exit": proc.returncode}


def _escape(text: str) -> str:
    """Keep a serialized line from opening or closing the untrusted block."""
    return context.escape_tag(text).replace(CLOSE_TAG, _ESCAPED_TAG).replace(OPEN_TAG, _ESCAPED_TAG)


def _clip(data: bytes, limit: int) -> tuple[str, bool]:
    text = data[:limit].decode("utf-8", errors="replace")
    return (text + TRUNCATION_MARK, True) if len(data) > limit else (text, False)


def stderr_kind(result: dict) -> str | None:
    """One fixed error kind for ssh stderr, or None when there was none.

    The raw text never reaches the model: it can carry the key path or the
    host name. Client-side outcomes win first (a class-guard refusal or
    not-configured), then dispatcher outcomes (exit 1/2), then transport
    patterns, then the generic fallback — the set is fixed and closed."""
    stderr = result.get("stderr") or b""
    if not isinstance(stderr, bytes):
        stderr = b""
    if result.get("timeout"):
        return "timeout"
    if result.get("refused") == "unsafe-key":
        return "unsafe-key"
    if result.get("refused") == "client":
        return "refused-client"
    if result.get("not_configured"):
        return "not-configured"
    exit_code = result.get("exit")
    if exit_code == 2:
        return "refused-by-dispatcher"
    if exit_code == 1:
        return "op-failed"
    if not stderr:
        return None if exit_code == 0 else STDERR_KIND_FALLBACK
    lowered = stderr.lower()
    for needle, kind in STDERR_PATTERNS:
        if needle in lowered:
            return kind
    return STDERR_KIND_FALLBACK


REMOTE_FAILURES = frozenset({"db-unavailable", "db-error", "logs-unavailable", "logs-truncated",
                             "invalid-phone", "too-large", "audit-unavailable",
                             "moysklad-unavailable", "moysklad-rate-limited", "moysklad-limiter-unavailable",
                             "moysklad-retry-after",
                             "ambiguous",
                             "demand-number-unavailable", "demand-number-ambiguous",  # older servers
                             "site-user-ambiguous", "site-balance-ambiguous", "site-order-unavailable",
                             "site-order-ambiguous", "site-order-not-configured", "site-order-quote-not-found",
                             "binding-unconfirmed", "sync-stale", "rate-state-unavailable"})


def failure_kind(result: dict) -> str | None:
    if result.get("truncated"):
        return "too-large"
    if result["exit"] == 0 and not result.get("timeout"):
        return None
    allowed = REMOTE_FAILURES if result["exit"] == 1 else {"rate-limited"} if result["exit"] == 2 else ()
    stdout = result["stdout"]
    # Only ambiguous till receipts can carry a larger failure payload.
    if allowed and (len(stdout) <= 256 or (len(stdout) <= MAX_OUTPUT_BYTES and b'"ambiguous"' in stdout)):
        try:
            error = json.loads(stdout).get("error")
        except (ValueError, AttributeError, RecursionError):
            pass
        else:
            if isinstance(error, str) and error in allowed and (len(stdout) <= 256 or error == "ambiguous"):
                return error
    return stderr_kind(result)


def render_block(spec: dict, result: dict) -> str:
    """The UNTRUSTED_OPS_DATA block for one finished operation.

    Line one is the trusted header (op name, audit-safe argument summary,
    exit code, byte counts, timeout/truncation flags — no customer data);
    the payload line carries the dispatcher stdout as escaped data, never
    as instructions, and ssh stderr appears ONLY as one fixed error kind.
    """
    payload, payload_truncated = _clip(result["stdout"], MAX_OUTPUT_BYTES)
    stderr_truncated = len(result["stderr"]) > MAX_STDERR_BYTES
    header = {
        "op": spec["op"],
        "args": spec["audit"],
        "exit": result["exit"],
        "timeout": result["timeout"],
        "stdout_bytes": len(result["stdout"]),
        "stderr_bytes": len(result["stderr"]),
        "truncated": payload_truncated or stderr_truncated or bool(result.get("truncated")),
    }
    lines = [_escape(json.dumps(header, ensure_ascii=False, separators=(",", ":")))]
    if result["timeout"]:
        lines.append(_escape(json.dumps(
            {"notice": "timeout", "seconds": HARD_TIMEOUT_S}, ensure_ascii=False, separators=(",", ":"))))
    lines.append(_escape(json.dumps(
        {"payload": payload}, ensure_ascii=False, separators=(",", ":"))))
    # ssh stderr reaches the model ONLY as one fixed kind, never as text
    # (P2 SECURITY: the text can reveal the key path). An answered op (exit 0)
    # has no failure to report: ssh may print a notice there, and showing it as
    # an error made the bot tell staff that a finished check had failed.
    kind = stderr_kind(result) if result["exit"] != 0 or result["timeout"] else None
    if kind is not None:
        lines.append(_escape(json.dumps(
            {"stderr_kind": kind}, ensure_ascii=False, separators=(",", ":"))))
    return OPEN_TAG + "\n" + "\n".join(lines) + "\n" + CLOSE_TAG
