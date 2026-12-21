# HWwork Companion subscription backport

Prepared source only. This directory does not install anything, edit a plugin
cache, stop an existing broker, or change service/resource limits.

## Decision and scope

Companion 1.0.6 multiplexes downstream tasks onto one Codex app-server connection.
The original broker forgets routing ownership at socket close but does not release
that connection's thread subscription. Completed tasks can retain a separate MCP
process set indefinitely. Removing that subscription is the narrow lifecycle fix.

The first patch is the exact four-file diff of [upstream PR707](https://github.com/openai/codex-plugin-cc/pull/707),
base `db52e28f4d9ded852ab3942cea316258ae4ef346`, head
`162f7e8d5ca87a547555e7defd143a9c6ced832a`. It introduces per-socket ownership,
final-owner unsubscribe, bounded retries and a bounded reacquisition gate.
The installed broker preimage reported by root is independently identical to this
base: Git blob `1954274fe7c743ef5a6c971f65ba742b443364e3`, SHA256
`08c88af645a853c862c761d594267c227f62e543153d36d0d6a6912f9a843721`.
The protocol preimage SHA256 is
`2b040ea966c399ae67c68f36743b4677001a108e1a0d73f28fcd6570e7fade79`.

`safety-regressions.patch` is our additional bounded correction. A regression
failed on PR707: A creates a parent and child; B resumes the parent after the
child notification; A disconnects; the child is unsubscribed although B still
owns its parent. We retain causal relationships while owned, inherit existing
descendants when a parent gains an owner, and roll back only newly acquired
memberships if the request fails. Relationships survive a failed explicit
unsubscribe that restores ownership, and are pruned when ownership ends.
No process signalling was added to the runtime broker.

The same patch also preserves `thread/started` and `thread/name/updated` metadata
buffered before a `turn/start` response. The existing full-suite subagent-label
test failed intermittently on PR707 because the buffer path dropped that metadata;
a deterministic batched-delivery regression failed before the one-line fix and
passed afterwards. The buffer now uses the same rule as later notifications.
This adds one runtime file to the live preimage check: `scripts/lib/codex.mjs`,
Git blob `fead00cc44c8b945a292481c490ba0a50b0c5c64`, SHA256
`7d5324073c0479ec4cab8b1c1fb1fe401addebb7c64130118df7350fca0f6466`.
Root must verify this installed preimage before any live backport.

The sibling package [`../codex-companion-idle-recycle`](../codex-companion-idle-recycle/)
(`idle-recycle.patch`, stacked on this one without changing `manifest.json` or
`build.py`, whose hashes other packages pin) adds insurance against the upstream defect
itself (Codex 0.162.0 keeps a full MCP set per loaded thread,
[openai/codex#30408](https://github.com/openai/codex/issues/30408),
[#35485](https://github.com/openai/codex/issues/35485)), which unsubscribe cannot
cure while the app-server keeps the thread loaded. The broker exits, closing its
app-server (and with it every MCP generation), once it has had 0 connected clients,
no request in flight and no running turn for `HW_CODEX_BROKER_IDLE_SEC` seconds
(default 600; `0` disables; malformed value means default). "Request in flight" is
a counter of requests sent to the app-server and not yet answered; it does not depend
on any client socket, so a client that left mid-request cannot make the broker look
idle, and the full period restarts after the last response. A running turn is taken
from the app-server's own `turn/started` / `turn/completed` notifications, so a turn
whose client has gone still counts as work. If a `turn/completed` is lost, the broker
does not stay forever and does not guess: when the period has passed with only
"running" turns left, it asks the app-server (`thread/read`, `ThreadStatus`); a thread
that is not `active` ends its turns, an `active` one restarts the
period, and so does every other answer. Only one failure counts as "the thread is gone":
JSON-RPC `-32600` whose message is `thread not loaded: <id>` (or `thread not found: <id>`,
`no rollout found for thread id <id>`) naming that thread, the answer Codex 0.162.0 gives
for an unknown id (checked against the 0.162.0 binary). `-32603`, `-32602`, `-32000`,
`-32601`, other `-32600`, a dropped connection or a timeout leave the turn counted. Any connection,
request or notification restarts the whole waiting period. On exit the broker first
stops accepting connections and removes its socket and pid file, then closes the
app-server; a client that connected in that instant has its initialize retried (at
most twice, never a user request) against a fresh broker that `ensureBrokerSession`
starts, because the dead endpoint is found in `broker.json`. The app-server runs in its
own process group (Linux/macOS; not applied on Windows). Closing it is bounded at every
step: stdin is closed and the app-server gets 2 s to leave; then SIGTERM to the group
and a wait of `HW_CODEX_APP_SERVER_KILL_GRACE_MS` (default 2000); then SIGKILL to the
group and a final 2 s wait. An app-server that ignores EOF and SIGTERM is therefore
dead in a finite time. The group is signalled only while its leader is unreaped (Node
reaps it just before 'exit'; a group number is not reissued while the leader holds it),
so the number is certainly ours; once the leader has exited, nothing is sent to any
group. By construction a foreign process cannot be hit; the price is that processes
outliving a leader which left on EOF or TERM are not chased. An MCP server that makes its own `setsid` also leaves the group
and is not reached (the safety net is the future per-session cgroup, task A1).
A client that sets `CODEX_COMPANION_APP_SERVER_ENDPOINT` itself bypasses
`ensureBrokerSession`; Companion does not set it, so no standard path does.

Codex [0.162.0 schema](https://github.com/openai/codex/blob/rust-v0.162.0/codex-rs/core/config.schema.json)
already defaults `thread_unload_delay_secs` to 60. Its
[lifecycle implementation](https://github.com/openai/codex/blob/rust-v0.162.0/codex-rs/app-server/src/request_processors/thread_lifecycle.rs)
requires no subscribers and no activity before unloading; setting 60 again cannot
remove a retained subscription. Unsubscribe releases subscription, not an active
turn. The real-process canary checks this distinction.

Community reports describe separate broker lifetime and lost-state defects:
[605](https://github.com/openai/codex-plugin-cc/issues/605),
[753](https://github.com/openai/codex-plugin-cc/issues/753), and
[580](https://github.com/openai/codex-plugin-cc/pull/580).
[526](https://github.com/openai/codex-plugin-cc/issues/526) documents shutdown races.
Those findings support avoiding an unconditional broker kill: a disconnected turn
can remain active, and a cwd can be shared. This backport does not retroactively
reap existing leaked processes, repair every broker-state failure, or reserve peak
fanout capacity. PR454/461/460 are unchanged.

## Reproduce the source export

Requires Python >=3.12, Git and a local upstream checkout containing the pinned
base. The builder uses `git archive` of the immutable base; source checkout HEAD,
dirty files and branches are not modified. The new output's parent must exist.

```sh
python tools/codex-companion-backport/build.py \
  --source /path/to/codex-plugin-cc \
  --output /path/to/new-companion-export
```

The builder checks both patch digests, before/after file hashes, and refuses an
existing output (including symlinks) or a destination within the source checkout.
Failure removes only its newly created export. `HW_BACKPORT_MANIFEST.json` records
the exact source and patch identities. The export includes upstream Apache-2.0
LICENSE and original plugin metadata; the backport identity is in its manifest.
Treat that manifest and both patches in this repository as source of truth.

The delivered Companion Git bundle preserves the local final commit for review;
it has the pinned base as a prerequisite. Import into an independent review clone:

```sh
git bundle verify /path/to/companion-source.bundle
git fetch /path/to/companion-source.bundle fix/hwwork-subscriptions:review/hwwork-subscriptions
```

Then `manifest.json.final_commit` is available as an independent full-tree oracle:

```sh
COMPANION_UPSTREAM_SOURCE=/path/to/review-clone \
  python -m unittest discover -s tools/codex-companion-backport -p test_build.py -v
cd /path/to/new-companion-export
node --test tests/broker-subscriptions.test.mjs
node --test tests/*.test.mjs
```

The upstream TypeScript check covers app-server client modules/protocol types;
its tsconfig does not include the broker. Check broker syntax separately with
`node --check plugins/codex/scripts/app-server-broker.mjs`. Generate API types with
the exact Codex 0.162.0 binary before running the upstream tsc check.

## Isolated canary

`canary.py` requires Linux `/proc`, Python pidfd support, Node, and a binary named
`codex` reporting exactly `codex-cli 0.162.0`. It creates a fresh HOME, CODEX_HOME,
cwd and temporary files. It passes an allowlist environment without account keys,
plugin discovery or user credentials. The only configured model provider is its
loopback Responses mock; it rejects Authorization headers. Its stdio MCP sentinel
exposes no tools. The supported setup is based on upstream
[thread-start tests](https://github.com/openai/codex/blob/rust-v0.162.0/codex-rs/app-server/tests/suite/v2/thread_start.rs)
and [Responses fixtures](https://github.com/openai/codex/blob/rust-v0.162.0/codex-rs/core/tests/common/responses.rs).

Run only with adequate headroom and a new isolated cwd. On HWwork root must first
confirm native Orca responsiveness, available memory/PIDs, and that active writers
and checks remain intact. Do not run this to add load to a degraded HWwork.
The completed container tests need no HWwork access.

```sh
python tools/codex-companion-backport/canary.py \
  --plugin-root /path/to/new-companion-export/plugins/codex \
  --codex-bin /path/to/0.162.0/bin/codex --mode patched
```

Expected: completed sentinel MCP handshake, sentinel live before disconnect,
natural sentinel exit about 60 seconds after final-owner release, an independently
responsive broker, `thread/unsubscribe` probe `notLoaded`, zero owned descendants
after cleanup. The probe runs after the lifetime observation and cannot cause it.
Control mode on an unpatched base must retain its sentinel beyond 90 seconds and
return `unsubscribed` when finally probed.

For active work/result/shared-owner acceptance through the real Codex backend:

```sh
python tools/codex-companion-backport/canary.py \
  --plugin-root /path/to/new-companion-export/plugins/codex \
  --codex-bin /path/to/0.162.0/bin/codex --mode patched \
  --active-turn-hold-seconds 70 --shared-hold-seconds 70
```

This makes one synthetic local model response. The real Codex turn stays active
without subscribers for >60 seconds, then persists its completed result before
reacquisition. `thread/read` must retrieve that completed marker. A second owner
then keeps the thread/MCP alive for >60 seconds after the first owner closes;
final release must allow natural unload. This is not an external model run or a
production HWwork acceptance test.

The JSON receipt includes source broker digest, version, timings, probe and owned
cleanup status. Retained `/tmp/hw-companion-canary-*` logs contain only synthetic
canary data. Cleanup targets only identities discovered under the created broker,
verifies root PID/start ticks and uses pidfd to avoid PID reuse. It never selects a
process by name or kills a shared PGID.

## Delivery, canary routing and rollback

Root owns publication/live integration and any extra permissions. No publication
or installation was performed during preparation. Before routing an actual new
Companion session to this export, root must choose the supported local-plugin
mechanism and verify its effective source path+digest. Use a distinct canonical
cwd and separate plugin data so it cannot attach to an old shared broker. Changing
the file behind an already running broker does not update that process.

For broader acceptance, a new isolated authorized session must preserve task output
and show natural exit of its exact MCP descendants after inactivity, while native
Orca and a second active/shared task remain responsive. Record identities and
before/after counts; a reduced tool schema is not evidence of process exit.

Rollback is routing subsequent isolated sessions back to the previous immutable
plugin source. Do not replace files underneath a running session or terminate
unknown writers. Let owned active turns finish and results be retrieved, then
close only that canary's clients. Existing broker/state cleanup requires its own
verified ownership plan and is outside this patch.

## Installation (not performed here; root, one maintenance window)

Evidence on 2026-11-03: the live broker (state dir `codex-openai-codex`, started
2026-11-02 15:54) runs the unpatched 1.0.6 broker, SHA256 `08c88af6...`
(`marketplaces/openai-codex` and `cache/openai-codex/codex/1.0.6` are identical,
no `unsubscribe`). The separately installed `hollywool-companion-pinned` copy
(`1.0.6-hw.prev-rev`) has no state directory and has never started a broker;
it is a different build and not what this package replaces.

The stacked export changes exactly five runtime files under `plugins/codex/` (the
`tests/` files are not installed). Paths below are relative to the installed plugin root
(`~/.claude/plugins/cache/openai-codex/codex/1.0.6`, and the same files in
`marketplaces/openai-codex/plugins/codex` if it is kept in sync):

| File | Preimage SHA256 (stop on mismatch) | Final SHA256 |
|---|---|---|
| `scripts/app-server-broker.mjs` | `08c88af645a853c862c761d594267c227f62e543153d36d0d6a6912f9a843721` | `2cbafd6027398cd0129678e81becb127abd12c7a9a431096d97bcb86ad261ac3` |
| `scripts/lib/app-server.mjs` | `6a2449d61f480483898369d437680951a62789fc0ad5893573ce93265b904d0e` | `841646afab679de403ce2db04adaaa9546b22f2ae66454be5b0c2c7aa5477cd4` |
| `scripts/lib/idle-tracker.mjs` | file absent | `bb857350714206e57f5cc73c928a963e5173aa473ad500612c0812c55db60ac1` |
| `scripts/lib/codex.mjs` | `7d5324073c0479ec4cab8b1c1fb1fe401addebb7c64130118df7350fca0f6466` | `fa4736d1b7b85fc114cffdb8e868d78f62f348073e21d18419c6f0bc86f1119a` |
| `scripts/lib/app-server-protocol.d.ts` | `2b040ea966c399ae67c68f36743b4677001a108e1a0d73f28fcd6570e7fade79` | `5781f98e7fdd140e24764a30abbc0e07615499ed2f5319bcaa767a8f61ae26d0` |

`scripts/lib/idle-tracker.mjs` is new: the preimage is "the file does not exist"
(if it exists, stop). Preimage = the file as installed (the `before` of the first stage that touches it, in `manifest.json`); final = the `after` of the last stage (`../codex-companion-idle-recycle/manifest.json` where it changes the file). Hashes come from `files.*` in `manifest.json` and in
`../codex-companion-idle-recycle/manifest.json`; `test_build.py` checks that this
table, both manifests and the patches name the same set.

1. Build the export into a new directory with
   `tools/codex-companion-idle-recycle/build.py --source ... --output ...` (same
   arguments as `build.py` above; it applies this package, then the idle patch,
   and verifies every hash) from a checkout holding the pinned base. Run
   `node --test tests/*.test.mjs` there with a clean environment
   (`env -i PATH=... HOME=$(mktemp -d)`), expect all green.
2. Preimage check: `sha256sum` each of the five paths above in the installed target;
   the four existing ones must equal the preimage column, `lib/idle-tracker.mjs` must
   be absent. Any mismatch stops the install.
3. Backup (preimage and rollback): copy the four existing files to a new directory
   outside the plugin tree and write a `sha256sum` list next to them.
4. Replace: copy the five files from the export's `plugins/codex/scripts/...` over/into
   the installed target (the new one is created). No other file changes. Compare each
   with the Final column.
5. `node --check` on each of the five installed files (`app-server-broker.mjs`,
   `lib/app-server.mjs`, `lib/idle-tracker.mjs`, `lib/codex.mjs`; the `.d.ts` is
   not executable and is checked by its hash). Then import the broker's dependencies
   without starting it: `node --input-type=module -e 'import("<installed>/scripts/lib/app-server.mjs")'`
   and the same for `lib/idle-tracker.mjs` and `lib/codex.mjs` (must exit 0).
6. The running broker keeps old code until it exits. Do not signal it and do not send
   `broker/shutdown` while work is active: let it end with its session, or have the
   owner end it when no review/task is running. Existing leaked MCP generations are
   not reclaimed by this change.
7. Check after: in a new workspace, run one short `/codex:review` or task; the new
   broker (`broker.json` pid) must show `idle for` in its `broker.log` and be gone
   about `HW_CODEX_BROKER_IDLE_SEC` seconds after the last client (use a small value
   such as 30 in that shell for the check), its app-server and MCP children gone
   with it; the next call must start a new broker (new pid in `broker.json`).
   Watch process count and memory per broker over a day.
8. Rollback: delete the installed `scripts/lib/idle-tracker.mjs`, copy the four saved
   files back, compare with the saved `sha256sum` list and run `node --check` on them;
   brokers already running keep the code they started with.
