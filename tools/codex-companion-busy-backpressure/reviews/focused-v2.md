# Independent review: bounded busy-fallback candidate v2

Verdict: ACCEPTED for the narrow isolated fake-backend contract reviewed here. No blocking findings remain in this exact local runtime patch. Previous P2 request-scoped notification regression is corrected by preserving normal idle request routing and excluding full-history reads from concurrent bypass. This is not production acceptance or global resource admission.

Pinned scope:
- scratch base a9f46fcfbcb4e5a33a073a7f4ae9fa015ff274cb
- runtime patch SHA256 e7de9a1ef726986a491efcbb85dbd6e50ad4561a5297fc8075e63591ff57507e
- broker SHA256 a3e8df4f6e25f8042c0b2a77f84cff06aa149b09653f5b15b5a400359a53bb53
- codex.mjs SHA256 d1963d47c81799e7d28f63530bbe8d0bff0773906c299cf6edbe8a1d080225f8
- test SHA256 56ab2bbb6ced744bea300b0b3cf0b1edf4b3ed9985a21918c0dc23902a89e8da
- fake SHA256 1e22eb093e876822fb7999494ec284294df7a1f615e2dbae323eca6e36e2e2a0
- worker SHA256 0e502e423af6731a4d45bf829688c169bda7193a6a8f370d6465f6aa0b5fa6ec

Code review:
1. isConcurrentReadbackRequest only permits explicit metadata thread/read with string threadId, includeTurns:false and no other keys, or thread/list with integer limit1..100 and known Companion filter keys. Account/config reads and unknown/full-history options do not bypass a different active owner.
2. busyForOtherSocket gates the bypass; idle reads still follow the normal request-ownership branch. Codex0.162 thread_processor.rs862-880 sends a deprecation notice before replying for includeTurns:true on paginated history. The fixture models this notification-before-response ordering. It deliberately emits the notice for every explicit full-history read rather than modelling real history-mode persistence; this is an abstraction of the valid paginated branch, not evidence that a real ephemeral thread emits the notice.
3. The idle notice test asserts delivery to reader and none to the separate observer. The unsafe-read test asserts eight excluded requests return-32001, do not reach upstream, and create no notice on the active client. Thus active full-history requests cannot introduce this metadata misrouting.
4. One shared upstream appClient retains its unique monotonically allocated request IDs. Downstream original IDs are returned on the captured original socket. Delayed fixture responses expose upstream order7,8 -> reply8,7 while both downstream read IDs are identical; each client receives its own thread. Concurrent read branch never claims/clears active ownership, and active final output remains preserved across completion during the delayed reads.
5. Thread metadata/list handlers inspected at pinned Codex0.162 do not subscribe/load a runtime. Full-history hydration and auth/config side effects are excluded from concurrent bypass. Invalid types within permitted list filter names are still validated by upstream; this is not a general CPU/memory cost bound.
6. BROKER_BUSY no longer enters direct retry. The source/caller tracing from v1 remains unchanged: runners execute once, record failed status and exit/rethrow; only ENOENT/ECONNREFUSED retains direct retry. No internal automatic BUSY retry loop found. Account/config status calls can now reject while another client owns active work; this is intentional conservative scope, not transparent concurrent support for all reads.

Executed independently exactly once:
BUSY_EVIDENCE_DIR=/workspace/companion-busy-independent-review-v2/receipts node --test tests/broker-expansion.test.mjs
Exit0;7/7 passed;0 failed;0 skipped;duration11655.721924ms.

Cases and actual backend identities:
- overlap PID44725/start1323166: worker exits0,1,0; concurrent call rejected once with-32001; first and later task succeed;1start/1exit.
- readback PID44809/start1323350: worker exits0,0; existing thread and finalMessage preserved;1start/1exit.
- idle-notice PID44872/start1323476: reader receives one notice before its resolved response; observer receives none;1start/1exit.
- unsafe-reads PID44893/start1323509: all eight excluded calls rejected before upstream; active turn still completes;1start/1exit.
- reordered-ids PID44914/start1323547: upstream request IDs7,8 and replies8,7; equal downstream IDs isolated; finalMessage preserved;1start/1exit.
- interrupt PID44965/start1323655: worker exits0,0; active turn interrupted with one backend;1start/1exit.
- cleanup PID45028/start1323758: worker exit0; owner disconnect unsubscribed its idle thread while another task continued;1start/1exit.

Every receipt has broker/worker/backend/witness PID-start ticks and backend monotonic timestamps. Each matching backend exited code0. Each witness remained alive across broker teardown, then was explicitly cleaned as its own fixture. All owned identities were independently rechecked absent after the suite; remaining[] for all seven cases. Tests use fresh allowlisted HOME/CODEX_HOME and a network-free fake executable: no model, MCP or credentials. Fixture cleanup may terminate its exact owned broker; these are not natural production lifecycle observations.

node --check passed for broker,codex.mjs,test and fake; git diff --check passed. PR package repo remains clean at4472fb3c5a83025110dd5e25feec8b40b858a5ca; frozen Companion source remains clean ata9f46fcfbcb4e5a33a073a7f4ae9fa015ff274cb. No candidate source edits were made by reviewer.

Evidence: test.log, receipts/*.json and verification.json under /workspace/companion-busy-independent-review-v2.

Gaps: no real Codex0.162 v2 run, no full119-suite rerun, no live auth/config requests. This patch bounds only busy-to-direct fanout within one broker. ENOENT/ECONNREFUSED direct fallback, explicit direct flows, broker-start races/new cwd brokers, internal fanout and detached-descendant accounting remain outside its guarantee. No claim of global resource-budget enforcement. No HWwork, PR454, publication, merge, installation or denied-operation retry.

