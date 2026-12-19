> Historical910d514 evidence. The current local candidate changes the broker
> and runner again; its behavioral checks are NOT_RUN. See REVIEW-RETURN.md.

# Unconfirmed subscription release: source acceptance boundary

This fourth stage is based on the immutable PR465 source at
`32dce1eb8a367c9c5b0fdb7979d50c2fd6e27a9e`. It changes only the broker runtime;
previous busy-v2, containment and auth-status stages remain byte-identical.
Runtime patch SHA256: `d6762dce66820ab2de89da4466a0b6ef2e259ce00d9eb897c0838951b19c855d`.
Final broker SHA256: `0748c6b23e779981461cb0c907e20636ee89b17b77024ed70cca3b447d535de1`.

## Trigger and resulting behavior

Previously a hung or four-times-failed `thread/unsubscribe` could retain an
unowned subscription while unrelated new thread/start calls kept adding runtimes.
The broker now records release debt before sending cleanup. New independent work
receives RPC -32002 promptly while any debt remains. A success from an older
queued request, an invalid acknowledgement, skipped cleanup, timeout, restored
ownership or exhausted retries cannot clear the debt. Only a valid response from
the latest request for that thread clears it (`unsubscribed`, `notSubscribed`,
`notLoaded`, the generated Codex0.162 response enum). All debts must clear before
new work reopens. No replacement backend, process signal or broker shutdown is
added to runtime policy; there is no automatic stale-state recovery.

The gate runs before provisional claims and again immediately before forwarding
following an await. Disconnected clients cannot forward work after that gate.
An already-owned thread may resume, start another turn or compact through its
same socket; existing in-flight operations and their results continue. Thread
read/list/name, account/config status, interrupt and unsubscribe retain normal
routing/busy checks. This list does not grant concurrent read privileges:
includeTurns:false and the existing bounded metadata-list contract are unchanged.
Unknown methods, new owners, fresh roots, forks and reviews remain held.
Account/config can perform discovery; allowing them is not a pure-network claim.

## Tests and provenance

`release-hold.test.mjs` executes the actual broker in VM with fake transports and
upstream, not a rewritten policy. It creates no OS sockets or subprocesses.
Red against32d:2 PASS/12 FAIL, exit1. Green:14 PASS, exit0. Cases include hung and
exhausted retries, malformed ACK, multiple debts, repeated release/admission
cycles, same-owner continuation/shared-owner preservation, active notification
routing, explicit failure/restored owner, gate races, latest-generation ACKs and
idempotent close. Two queued-generation cases expose the actual internal cleanup
function solely in the VM harness. Initial incomplete harness runs awaited a
reply after destroying their fake client; they are preserved as incomplete,
not counted as product failures or natural process-exit evidence.

`fixtures.patch` adapts all original upstream test cases without deleting or
skipping them. The7-case socket fixture records the exact owned broker identity
before explicit-endpoint workers connect. Old expectations permitting new work
while cleanup was uncertain now assert HOLD and resume after ACK. The delayed
unrelated-owner case admits both owners before cleanup; it still checks causal
child notification ownership. The failed-child-release case verifies HOLD for
new ownership and existing-owner continuation/final cleanup. Setup expects its
intentional verified lazy broker and unknown status on config errors.

The opt-in upstream helpers clean only their own fresh private TMPDIR endpoints,
using graceful broker/shutdown and exact script/endpoint/recorded-byte checks.
Only after shutdown do they delete this test's unchanged broker.json so another
case reusing ROOT may install a different fake provider. This is fixture teardown,
not runtime recovery. Run serially with --test-concurrency=1; shared-root parallel
files are unsupported. The runner uses fresh HOME/CODEX_HOME and an environment
allowlist; fake binaries only, no account files, model/provider or MCP services.

Historical full runs are retained: first119/126 (seven changed-contract/fixture
assumptions); second125/126 (one old direct-mode expectation). Final full-suite
receipt and raw TAP are under evidence/final:126/126 PASS,0 skipped,exit0,97.23s.
Its journal records69 fake app-server starts and67 exit callbacks; all69
PID/start-tick identities were absent afterward. No exit code or cause is recorded by those callbacks; none is inferred as
natural from this journal. The raw receipt historical field
`recorded_graceful_exits` is interpreted here only as recorded exit events. The7 expansion fixtures have separate start/exit
receipts. Counts are per run, not cumulative.
The original119 cases are all retained, plus the7 adapted expansion cases.
Independent source/socket evidence is separately attributed in INDEPENDENT-REVIEW.md.

## Limits and safe later acceptance

This is a per-broker new-admission HOLD, not global resource reservation. It does
not bound existing-owner internal fanout, other cwd brokers, explicit direct
modes, old processes, malicious control requests, request-log growth, or rapid
successful jobs during Codex's normal unload delay. ACK proves upstream release
state, not actual MCP child exit; final native0.162 descendant/unload acceptance
is still required. A stalled upstream/event loop may preserve old resources;
new independent broker work remains held. No physical memory recovery claim.
Debt lives in this broker process; mixed-version writers sharing state are not
accepted. No automatic killing or deleting legacy/unknown brokers is safe.

For a later separately approved installation: export from the exact accepted
commit through build.py into a new immutable directory; verify every stage and
pre/postimage manifest. Preserve the old export, hashes and routing selection.
Use a new isolated cwd/state for the first canary and enough ancestor-cgroup
headroom; do not switch bytes under running processes or mix old/new writers.
Validate loaded-code identity, one backend, retained output/active/shared work,
HOLD under unacknowledged release, ACK recovery, and actual PID/start-tick child
exit after final owner release before cleanup (normal unload delay unchanged).
Do not infer natural exit from teardown. Stop rollout on unexpected new backend,
lost output/owner, recurring debt, residual owned descendants or unresponsive
readback. Roll back routing for future isolated launches to the preserved export;
leave running/unknown sessions intact and reconcile their state explicitly.
No install, merge, formal approval or HWwork action occurred in this source work.
