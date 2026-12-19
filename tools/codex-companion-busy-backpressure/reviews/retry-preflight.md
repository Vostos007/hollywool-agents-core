# Final independent preflight: attempt2

GO for exactly ONE bounded real0.162.0 attempt2, using the reviewed hashes below and existing scope. This approves the prepared harness for the authorized isolated test; it is not a canary result, production acceptance, publication or installation authorization. No actual runtime was launched by reviewer.

Frozen harness:
- /workspace/companion-expansion-diagnosis/evidence/real-v2-attempt2/run.py
- SHA256e597544805dcb1282398e21d45f9fe195658aa756e02fd65aaddaeba3f04160e
- worker.mjs SHA256b0ce064eb0091c714eca770c80046394a5cef870dc14f7d1489dcf8855972444
- preflight_test.py SHA2562117dbb905b4c6d6904aa21aa3707223e7e2bcdb41493441d9ac87af797ce12d
- runtime patch remains e7de9a1ef726986a491efcbb85dbd6e50ad4561a5297fc8075e63591ff57507e

Full prepared source, worker, pure tests and exact diff from prior reviewed harness were inspected. No new blocking harness defect found.

Independent pure execution:
python -B evidence/real-v2-attempt2/preflight_test.py
Exit0;5/5 passed in0.033s. Log: attempt2-pure-preflight.log alongside this report.
The pure tests import guarded modules but never call main; MockProvider uses FakeServer/FakeThread, so no sockets, model/MCP/backend/broker processes were created. Cases verify all record-call keyword contracts, nested backend logging, live/zombie/absent/PID-reuse distinctions, two unique response/message IDs, and optional-plugins/loopback/no-retry config.

Corrections checked:
- Fresh same-depth evidence directory preserves correct SOURCE and worker relative imports; chronology one-shot guard remains. Attempt1 remains separately frozen.
- No logging keyword expansion collision. Generated provider is derived from pinned helper AST source; unique IDs are checked by simulated two requests. For this sequential harness, owner.requests IDs remain stable within each held/released response.
- [features]plugins=false is confined to fresh canary CODEX_HOME, with pinned schema/feature/config/manager proof recorded by implementation owner. Required sentinel MCP is configured directly. This disables optional catalogue discovery rather than a security/auth gate. Still record actual subprocesses; do not claim total network isolation.
- Source/base/patch, native binary hash/size/version and initial native /proc identity are checked before scenario acceptance. Wrapper records every codex app-server start before exec; scenario asserts exactly one backend across rejected overlap and later turn.
- The response is held while overlapping expansion is rejected and metadata readback is exercised. Both synthetic task results and separate turn IDs/history are checked.
- Idle full-history notification remains on normal request ownership. A paginated history requires the deprecation notice.
- MCP is known live immediately before final owner release; matching sentinel exit journal is required before the post-exit subscription probe. Natural-exit elapsed time is recorded. Cleanup begins only in finally after these checks (or after a failure); a failure cleanup must never be relabelled natural acceptance.
- Backend shutdown observation is now explicitly named after-shutdown; it is an observation timestamp, not kernel exit time or natural-thread-unload evidence.
- Monitor exceptions are recorded and veto success. Cleanup incorporates owned start-journal IDs, uses identity-aware/pidfd signaling only on owned live fixtures if needed, and forced cleanup vetoes success.
- New live/zombie residuals are separate and each vetoes success. Old attempt1 zombie is observed before/after but excluded from new ownership and is never signaled/reaped by this harness.

Remaining limits:
No real attempt2 has been reviewed/executed here. OS/source behavior beyond pure paths is still unproved until runtime receipts arrive. Natural MCP interval must be evaluated from recorded timestamps, exit events and pre-probe/cleanup ordering. external_model_requests_configured:0 now accurately labels configuration rather than total traffic measurement. A50ms /proc monitor cannot capture every ultra-short-lived subprocess, so total-network/process-universe claims remain unsupported. PID/executable observations and start journals are the evidence for recorded ownership. No global resource-budget or fanout-reservation guarantee is added by this patch.

Any runtime failure must be preserved and reported without another retry under this authorization. No broad suite expansion needed.

