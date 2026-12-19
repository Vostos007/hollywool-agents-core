# Independent local review: auth status deadline follow-up

ACCEPTED for patch6a2a4e3486bb87569d8de75cc1c39413d23805161256c034f8105d81cb211fb9 over frozen928d4cbcd5711a04396becfe258107848cc5d7ea runtime. Test artifact274143a55e89d65c7ee1733885522c5b45aea25d1f72fbc3262a514a02bd9589. No blocking source finding identified. This acceptance is local source/synthetic behavior only; new packaging/commit review and CI remain separate.

Current metadata:
manifest-timeout.json SHA2567375a1aea1ac0a7a675872f70eafd90a832f3be62ec256efb1139cc35ece5197 matches current patch/test and both runtime pre/postimages. Original manifest.json/auth-probe.patch describe the preserved29 history and are not current timeout metadata.
Only lib/codex.mjs and scripts/codex-companion.mjs differ from supplied baseline.
Final lib/codex SHA256d456aa888c2c9ce67afeee9a167b53551af7ebd0ba0fcd3baf62611ea78fca0e, Gitblob51bf618ecf3095dc75ea053a470147deaa42cb2a.
Final companion SHA256f820bc929dec6044304de8be77b999eb7d5b203ec399d52099f3b41e083e4d0e, Gitblob226cb179f93c637806c1e241eb14b3d9a8f463d9.

Correctness reviewed:
- authStatusTimeoutMs defaults5000, rejects nonfinite/negative/nonnumeric values before connecting. CLI availability checks still precede this validation; no claim is made that the option bounds those checks.
- Exactly one timer/race surrounds the sequential account/read(refreshToken:false) then config/read(includeLayers:false,cwd) chain. It is not reset between reads and does not apply to model turns/long-running task APIs.
- Timeout returns loggedIn:null/unverified, aborts only its own connected client, and clears deadline in finally. Success/RPC/transport errors also clear the timer, preventing later unintended abort.
- Actual abortConnection marks closed and settles own pending requests in finally even if socket.destroy throws. Thus a late account response cannot launch a config continuation or replay. Pending rejection remains observed by the Promise.race/statusRead chain; no unhandled rejection was observed in tests.
- Cleanup failure is wrapped with deadline/cleanup in AggregateError, and returned detail identifies both timeout and own cleanup failure. The structured error object itself is local, not part of the status API.
- Existing client.close on already-aborted client resolves settled exitPromise; no second destruction, broker shutdown, provider cancellation or direct fallback is added.
- Separate connected client remains usable; a foreign pending result survives a busy rejected probe. These are fake transport/client ownership checks, not real provider/task acceptance.
- Earlier fresh serialized startup, explicit/legacy identity HOLD, nullable auth state and Boolean setup/login-consumer rules remain intact.

Independent checks:
1. node --test auth-probe.test.mjs
Exit0;46/46 passed,0 failed/skipped;11485.487014ms. Includes two real5000ms waits on fake transports for setup defaults.
2. AUTH_PROBE_SOURCE=/workspace/companion-auth-probe-history29/patched node --test --test-name-pattern='silent account/read times|silent config/read times|invalid auth budget|zero auth budget|one status deadline' auth-probe.test.mjs
Expected exit1;0passed/8failed,0skipped;1026.648581ms. Narrow red confirms absence of timeout/option validation in preserved29 without rerunning its entire red46.
3. Syntax checks for patched codex,companion and test passed.
Tests use extracted actual lifecycle/base/client/facade/auth/setup functions, fake spawn/availability/EventEmitter transports, and owned private filesystem. No actual subprocess/backend/socket/network/model operation or full70 suite was run. Test guard cleanup only aborts fixture clients.

Coverage includes silent account/config and late replies; whole-chain budget; timer cleanup on success/RPC/transport/timeout; invalid/zero budget; destroy failure; other-client usability; foreign busy pending result preservation; default setup deadline; known auth states and unknown consumers; provisional failure/concurrent startup identity guards. Method whitelist excludes thread/turn operations.

Limits:
- Five seconds bounds the account/config client-side chain only, not total startup/availability/initialization/close duration or synchronous event-loop stalls. Node timers assume a responsive event loop; extremely large finite custom values retain Node's timer-range behavior.
- Aborting this downstream transport does not prove upstream broker/account/config work was cancelled or completed. No provider-completion or global resource-bound claim is made.
- No real native auth/provider/backend/MCP integration or production acceptance. Prior real canary is an older payload; old928d CI3309passed/2skipped/17subtests is not CI evidence for this new patch.
- The29 history remains separately frozen; current manifest-timeout is authoritative for this follow-up.
- Published package worktree was clean at928d during review. No edits/publication/agents/backend/HWwork actions by reviewer.

Independent logs: timeout-green.tap,timeout-green.stderr,timeout-red-focused.tap,timeout-red-focused.stderr alongside this report. Integration acceptance must bind final packaged hashes/commit; no push or merge was performed by reviewer.

