# Independent review — final 70-test candidate

2026-10-30 19:10 UTC. **Reviewed local source fixes verified within socket-free scope; installation/live acceptance NOT established.** No new defect identified in the bounded-close delta.

Exact patch SHA256 `01d2d6c21ff1b1ca8a359c1eb96a32050e4e1ece84292ebe624b4c73ea54c1e4`.
App-server SHA256 `13016bcf790d2cc580015d4919075dd66d2cd9bcd4d121aedc648ad3b980e42e`.
Compared to preserved65 revision. Independent `node --test regression.test.mjs`: **70 PASS, 0 FAIL, 0 skipped/cancelled** (`independent-70.tap`). All13 current manifest patch/source/artifact hashes matched. This exact70 suite supersedes65 as current evidence; counts are not cumulative.

## Close delta verified
Successful-client close now has finite configurable1000ms default deadline. Normal end/close resolves with no forced destroy. Silent peer, synchronous end error, destroy error and invalid budget settle via own-connection abort. Original cause and optional cleanup cause remain under BROKER_CLOSE_UNCONFIRMED. Actual extracted outer wrapper tests confirm callback once and connection once, including ENOENT from end: no direct replay. Cleanup touches only this client's transport, not shared broker/process/provider operation.

Independent supplemental socket-free checks exercised actual extracted class/base close with concurrent and repeated calls, no-socket instance and late timer observation: first concurrent call rejects uncertainty, second resolves on settled exitPromise; one end/destroy/timer/clear total. Repeated close causes no new effect; no-socket close settles; no unhandled late timer rejection observed. Concurrent waiter resolving is idempotent transport-settled semantics, not proof first closure was graceful. Deadline is cleared in finally even if end throws synchronously before Promise.race attachment.

## Earlier corrections retained
The final70 rerun includes initialization timeout/close-before-connect/failed-abort regression cases, normal-close exitError semantics, callback non-replay, cooperative startup lock/uncertain outcome preservation and explicit endpoint identity guard cases. The reviewer previously independently checked their65 revision; reviewed close delta does not alter those guards.

## Acceptance boundary
Source-only, fake transport/backend and real private test filesystem. No real sockets/provider/backend/HW actions, forbidden session reads, escalation or remote writes. Timers assume responsive event loop. No external AbortSignal API was added. Installation, immutable exported code/fresh owned process/loaded-byte identity remain unverified; path equality is not byte attestation. Old callers ignore new cooperative lock: no mixed-version same-state acceptance. Real MCP descendants, subscription cleanup, shared-owner/final-owner unload and production resource recovery require separate live evidence. Local green tests do not authorize rollout or establish all issues fixed.
