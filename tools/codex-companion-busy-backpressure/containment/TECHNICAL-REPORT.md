# Reviewed Companion containment source transfer

2026-10-30. Source reviewed locally; not installed/live accepted.

Base: PR465 e13671a payload over PR464 package. Exact before/after hashes are in local-manifest.json; four original baseline files are included. Patched directory contains the supporting package snapshot, not a claim of published upstream state.

Fixes: callback at-most-once; cooperative startup lock with ownership/recovery HOLD; preserved provisional endpoint on uncertain startup; fail-closed explicit/env/reuse endpoint and script-path identity; shared SessionEnd containment; bounded readiness, initialization and own-client close. Initialization grace defaults5000ms and close grace1000ms, configurable finite nonnegative options. Only caller-owned sockets are aborted. Provider completion is not inferred from socket closure. Unknown/legacy identity requires explicit reconciliation, never automatic replacement.

Current exact suite70PASS/0FAIL, independently repeated. Earlier36/52/56/65 evidence is not cumulative current coverage. Selected prior red/green logs retained only because referenced by the unchanged local manifest. Final authority is INDEPENDENT-REVIEW-70.md and its exact patch hash. No real sockets/model/provider/HW work occurred in these tests.

Limits: timers require responsive event loop; same script path is not loaded-byte attestation; old writers ignore new cooperative lock. Production requires immutable export, fresh owned process, no mixed-version writers, original baseline/rollback and independent live checks. MCP descendants, subscription/final-owner unload and resource recovery remain unverified. No external AbortSignal interface added. No claim all issues fixed.

Private source handoff only: archive includes source, synthetic test records and technical review; no credentials, user correspondence or operational HW receipts. No repository publish/merge/deploy was performed by the packaging task.
