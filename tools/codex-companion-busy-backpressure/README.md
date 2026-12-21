# Companion busy backpressure and containment: source package

Prepared source only: not installed on HWwork or in a plugin cache. No process
restart, system limit, scheduler or security-setting change. The final broker
adds the local admission HOLD documented below.

This is a stacked addition to [PR464](https://github.com/Vostos007/hollywool-agents/pull/464),
pinned to package commit `prev-rev` and its
Companion source `a9f46fcfbcb4e5a33a073a7f4ae9fa015ff274cb`. This PR's base is
`fix/hwwork-companion-subscription-backport`; it does not duplicate or edit that
package. Retargeting after PR464 merges requires confirming the dependency files
are identical. No merge is authorized by this package.

## Local review-return and file-budget candidate (not yet published or tested)

The pending-creation gap and runner false-success correction are prepared on
local base910d514. Their new behavioral tests are NOT_RUN: normal hw-permit
preflight cannot see ancestor cgroup limits and returns mem_ok:false. No local
red/green, upstream rerun or independent acceptance is claimed for these bytes.
See [release-hold/REVIEW-RETURN.md](release-hold/REVIEW-RETURN.md) and
[release-hold/FILE-BUDGET.md](release-hold/FILE-BUDGET.md). The runner now enforces
30s on each case through an explicit native wrapper; the aggregate file CLI
limit is removed, while the existing bounded external supervisor is required. Existing
14/126 receipts and reviews below describe the prior910d514 payload only.

## Current release HOLD follow-up

The fourth stage `release-hold/runtime.patch` prevents additional independent
jobs while any upstream thread release is unconfirmed, including hung cleanup
and exhausted retries. Existing owners can continue, and cleanup/readback retain
their existing routing. Only a valid latest cleanup ACK clears each debt.
See [release-hold/REPORT.md](release-hold/REPORT.md) for exact policy, limits,
red/green, full upstream receipts and the later isolated acceptance/rollback plan.
This does not reserve global memory, stop internal fanout or prove real MCP exit.

The builder now exports adapted fake-only socket/upstream fixtures in addition
to the original historical inputs. Run the full suite in a fresh isolated sandbox:

```sh
python3 tools/codex-companion-busy-backpressure/release-hold/run-upstream.py \
  --source /path/to/new-export --evidence /path/to/new-private-evidence
```

Use the serial runner; it supplies fresh HOME/CODEX_HOME, private TMPDIR and no
credential variables. Its per-test fixture teardown closes only its own broker
and clears only unchanged test metadata. It is not production state recovery.

## Current auth-status follow-up

The active third stage is `auth-status/runtime.patch`, SHA256
`6a2a4e3486bb87569d8de75cc1c39413d23805161256c034f8105d81cb211fb9`.
Fresh auth probes now use the same serialized/identity-checked lifecycle, without
reuse-only false logout or direct fallback. Both connection and account/config
errors return unknown (`loggedIn:null`), while confirmed logged-out responses
remain false. Setup readiness remains Boolean and unknown status does not
prescribe another login. A finite nonnegative `authStatusTimeoutMs` option
(default5000ms) bounds the combined account/config status chain. Its timer is
cleared on success/error/timeout; timeout aborts only the probe's transport and
settles its pending RPCs. Shared broker/work is not cancelled or replaced.
Initialization/startup retain their existing bounds; task RPC timeouts are not
changed. Responsive event-loop scheduling is required.

The unchanged original70 inputs remain in `containment/`. The accepted29 version
is preserved in `auth-status/history29/` with its patch/tests, red/green and
independent review; it lacked a status-RPC deadline and is historical. The new46
cases cover both silent peers, one chain budget, late replies, timer cleanup,
abort error, foreign connection/work preservation and setup consumers in addition
to the previous auth scenarios. New independent source review is
`auth-status/INDEPENDENT-REVIEW.md`; this is synthetic source acceptance only.

```sh
python3 tools/codex-companion-busy-backpressure/auth-status/run-tests.py \
  --containment tools/codex-companion-busy-backpressure/containment
# Or after export:
python3 /path/to/new-export/tests/hw-auth-status/run-tests.py \
  --containment /path/to/new-export/tests/hw-containment
```

This runner executes current46 and the preserved70 test cases against the SAME
final five source snapshots. CI verifies their patch/preimages/postimages and
export correspondence. It requires POSIX, Python3 and Node.js supporting
`import.meta.dirname`; no native Codex, model/backend/network/auth account is
used. Fake test subprocesses run in an owned test session for timeout cleanup.
No success is claimed if fixture timeout cleanup is needed. These results do not
prove upstream cancellation or real-provider/MCP/production acceptance.

## Reviewed containment follow-up

The additional runtime delta is `containment/local-fixes.patch`, SHA256
`01d2d6c21ff1b1ca8a359c1eb96a32050e4e1ece84292ebe624b4c73ea54c1e4`.
It prevents replay after entering a callback, serializes cooperative startup,
preserves provisional identity after an uncertain startup, verifies the recorded
script/endpoint on existing-broker routes, and leaves a shared broker intact on
one client's SessionEnd. Readiness, initialization and own-client close have
bounded waits. Unknown state holds for explicit reconciliation. Only the owning
client transport is aborted; provider completion is not inferred from disconnect.

Eight original text files were transferred and individually hash-verified after
the Library archive could not be downloaded. They are preserved unchanged under
`containment/`, with baseline/patched snapshots reconstructed from this package
and the exact patch. The archive itself and historical TAP files listed in
`containment/local-manifest.json` were not received. Our separate local70 TAP
is under `containment/evidence/`; it is not the independent reviewer's raw log.
The supplied independent70 review states its own scope and limits.

The builder applies and verifies busy-v2, containment, auth-status, then release-HOLD.
`manifest.json.runtime` describes v2; `containment.runtime` records the historical
containment stage, and `auth_status.runtime` overrides the final two files.
Original payload, containment snapshots and previous archives remain unchanged.
Final `auth-status/patched` snapshots must match actual exported runtime bytes.

```sh
python3 tools/codex-companion-busy-backpressure/containment/run-socket-free-tests.py
# Historical containment-only export recipe (before the auth-status stage):
python3 /path/to/new-export/tests/hw-containment/run-socket-free-tests.py
```

These70 cases use fake transports/backend and private filesystem/fake worker
processes, with no real sockets/provider or new native backend. They cover
callback/close replay, startup races, cancelled-holder lock retention, metadata
write failures, legacy/mismatched identities, shared SessionEnd, handshake and
close deadlines. The unchanged adapter relocates only a temporary test copy.
Repository CI verifies these historical inputs and runs the70 cases against the
current final snapshots alongside auth46, as described above.

The real0.162 evidence below applies to the earlier prev-rev busy-v2 runtime. It
is not a real-process canary for this containment follow-up. Installation/live
acceptance remains unestablished: same path is not loaded-byte attestation, old
callers ignore the new cooperative lock, and mixed-version same-state use is
not accepted. No cleanup/replacement of unknown or legacy brokers is automatic.

## Problem and bounded change

While a task owns the shared broker, another Companion call receives
BROKER_BUSY(-32001). The previous library retried its entire callback against a
new direct app-server, expanding process/MCP concurrency despite the busy signal.
`runtime.patch` removes that busy-to-direct retry. The caller fails once;
existing work continues, and later work can use the existing backend.

Readback uses an explicit narrow exception while another socket owns work:

- thread/read requires a string threadId, explicit includeTurns:false and no
  other options. Full-history hydration can emit request-scoped notices.
- thread/list requires integer limit1..100 and only Companion's known metadata
  filter keys: cwd,limit,sortKey,sourceKinds,searchTerm. Upstream still validates
  their types. This is not a bound on metadata scan cost.
- Idle requests retain normal activeRequestSocket notification routing.
  Account/config reads and unknown options do not bypass a different active owner.

An earlier broad read bypass lost an idle full-history deprecationNotice. A test
failed before the correction; the current patch preserves that notice on the
requester's socket. Account/read is deliberately excluded: even refreshToken:false
can perform authentication/routing HTTP discovery. Interrupt and ownership-aware
disconnect cleanup retain their existing paths.

Exact runtime patch SHA256:
`e7de9a1ef726986a491efcbb85dbd6e50ad4561a5297fc8075e63591ff57507e`.
The two runtime pre/post SHA256 and Git blobs, three focused test hashes, dependency
digests and evidence digests are in manifest.json.

## Reproduce without installing

Python3.12+, Git and a local upstream Git checkout containing PR464's pinned base
are required. The dependency builder exports its immutable base and two patches;
this builder verifies the v2 preimages, applies runtime.patch, then verifies and
applies containment/local-fixes.patch and auth-status/runtime.patch in order.
It adds the historical fixtures plus current relocatable auth/containment tests.
It refuses existing/source destinations and removes only its newly created export on failure. Both manifests
remain in the export; HW_BUSY_BACKPRESSURE_MANIFEST.json records all four stages.
The auth_status postimages/sources identify the final overridden files and
all five source snapshots used by current tests.

```sh
python tools/codex-companion-busy-backpressure/build.py \
  --source /path/to/codex-plugin-cc --output /path/to/new-export
COMPANION_UPSTREAM_SOURCE=/path/to/codex-plugin-cc \
  python -m unittest discover -s tools/codex-companion-busy-backpressure -p test_build.py -v
cd /path/to/new-export
python3 tests/hw-auth-status/run-tests.py --containment tests/hw-containment
```

The preserved historical v2 fake backend exposes no model/MCP dependency. Its seven cases
cover rejection without a second backend, safe readback/output, idle notice
ownership, unsafe read exclusion before upstream, delayed/reordered responses
with identical downstream IDs, interrupt, and final-owner cleanup. Each fixture
records PID/start ticks, actual backend starts/exits and an independent witness.
The original seven-case input remains immutable in payload/. The fourth-stage
fixtures.patch records the fixture-owned broker identity before workers connect;
the exported seven cases exercise the final contract. Its earlier results remain
historical evidence, while new receipts are under release-hold/. The repository CI
checks verify the package/raw archives and run current46+70 socket-free cases;
they do not launch a real Codex canary. The final adapted upstream suite retains all119 original cases plus7 expansion
cases. Its new fake-only results and failed adaptation attempts are preserved
under release-hold/evidence/. Native shared/readback/MCP acceptance remains a gap.

## Actual evidence

Evidence archives are lossless tar.gz files containing original manifests/logs
and executed harnesses, not executable installation scripts. Inspect in a new
directory; archived harnesses preserve original cloud paths and must not be run
blindly. Native binary and credentials are not included.

- focused.tar.gz: original fanout red evidence; routing red0/2; corrected7/7;
  three existing shared/unsubscribe tests passed. Independent focused review is
  reviews/focused-v2.md and independently repeated7/7.
- attempt1.tar.gz: one real0.162 attempt failed exit1 on a duplicate logging
  keyword before overlap/readback/lifecycle assertions. Its synthetic result
  completed after cleanup released the mock; its MCP exit is NOT natural-unload
  acceptance. Review: reviews/failed-real.md.
- attempt2.tar.gz: one explicitly authorized corrected retry passed exit0 on
  exact runtime v2. Full harness preflight included pure5/5 locally and independently.
  Reviews: reviews/retry-preflight.md and reviews/real-v2.md.

Real attempt2 used official Codex0.162.0,294410952bytes,SHA256
`50ed828f357c655a3c82054d346cab8434f24901f14ec19b8267571bdd008b38`.
One app-server45926/start1421474 served the first and subsequent resumed turn.
Overlap failed once with-32001. Both synthetic results persisted; real active
includeTurns:false read succeeded; idle paginated history delivered its specific
deprecationNotice before its response. Sentinel45981/start1421528 exited naturally
after60.049605676s, before the post-exit probe(notLoaded) and cleanup. The default
unload delay was not changed. All10 new owned identities were absent after ordinary
broker shutdown; no forced cleanup, monitor errors or new zombies.

Fresh allowlisted HOME/CODEX_HOME contained no account/model credentials. Two
synthetic model requests used loopback with no Authorization and unique SSE IDs.
Attempt1 nevertheless discovered the optional plugin catalogue via git ls-remote;
one adopted zombie45412/start1366379 remains separately recorded and was not
signalled. Attempt2 used documented optional [features]plugins=false and observed
no git commands. This is not a claim of total network isolation. Source proof and
raw child-command observations are in attempt2's archive.

The historical v2 evidence validates one isolated backend/sentinel and two short synthetic turns. It
does not reserve global resources or fix ENOENT/ECONNREFUSED fallback, explicit
direct modes, new-cwd brokers, internal fanout or detached-descendant accounting.
It neither reaps old running processes nor proves production-load acceptance.
Any later canary needs its own isolated cwd/headroom review; any installation
needs separate authorization. Rollback of a future source export means selecting
the unchanged PR464 export for new launches; do not kill existing sessions to
switch payloads.
