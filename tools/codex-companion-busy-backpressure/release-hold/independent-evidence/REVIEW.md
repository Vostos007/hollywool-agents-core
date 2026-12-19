# Independent source review: H-UNSUB-ACCUMULATE release HOLD

ACCEPTED for narrow broker-local behavior on runtime.patch SHA256d6762dce66820ab2de89da4466a0b6ef2e259ce00d9eb897c0838951b19c855d, patched broker0748c6b23e779981461cb0c907e20636ee89b17b77024ed70cca3b447d535de1 and VMtest19b967a1a819bfe14c688e2494d4fa06b6105ba70343feaa00bc2b5a90306428. No blocking runtime defect identified. This is source/fake-backend acceptance, not production or final packaging acceptance.

Implementation:
- Separate unconfirmedReleases Set is marked synchronously before sending/awaiting unsubscribe. Failure, exhausted retries, malformed result and queued skipped outcome retain debt.
- Only valid unsubscribed/notSubscribed/notLoaded response from the current latest pending entry clears that thread's debt. Older responses cannot clear a later queued release. Other indebted threads keep global HOLD.
- Initial gate precedes provisional claims. Pre-forward gate after await rechecks live socket and original ownedBeforeRequest, so newly manufactured provisional ownership cannot self-authorize a new resume/turn when debt arose meanwhile.
- Independent new thread/start,fork,review,unrelated resume/turn and unknown methods receive-32002 before forwarding. Existing same-socket owned resume/turn/compact remains allowed; already-forwarded work/results are not cancelled.
- Metadata/control exemptions do not replace existing busy/readback parameter-routing policy. Normal idle notification ownership remains; restricted concurrent readback and interrupt routing are unchanged.
- Explicit unsubscribe failure restores owner while retaining debt. Existing owner may continue, but new independent work stays held until acknowledged cleanup.
- No broker/direct fallback, process kill, replacement, scheduler or global admission system added. Runtime error passes through existing at-most-once caller logic.

Independent verification:
1. node --test release-hold.test.mjs
Exit0;14/14 passed,0skipped;3197.156555ms,empty stderr. Actual broker control flow executes in VM with fake upstream/net, no sockets or processes. Covers repeated held admissions/logical subscription retention, metadata/control, final debt clearing, exhausted retries, malformed ACK, same/shared owners, active stream routing, successful cycles, debt during admission yield, explicit close/idempotency/error restoration, latest queued generation and lost socket.
2. Adapted patched/tests/broker-expansion.test.mjs with Node --test --test-concurrency=1 --test-timeout=30000
Exit0;7/7 passed,0skipped;9922.259318ms,empty stderr. Fresh allowlisted HOME/CODEX_HOME/TMPDIR/data and fake codex executable only; no real native/model/MCP/credentials. Own test supervisor uses reviewed group-timeout helper,45s bound; timeout cleanup was not needed.
Each socket case recorded1backendstart/1exit, preserved its independent witness through broker teardown, and all recorded PID/start-tick identities were rechecked ABSENT:
cleanup11652/1390238;idle-notice11230/1390052;interrupt11475/1390180;overlap10835/1389802;readback11073/1389946;reordered-ids11320/1390103;unsafe-reads11266/1390078.
Raw receipts and independent PID-state verification are under this review directory. The seven socket cases validate general broker compatibility; unsubscribe-failure/HOLD behavior in the independent run is VM-based.
3. Exact patch applied to a temporary copy of baseline broker, resulting bytes matched supplied patched broker. Syntax passed for broker,VMtest,helpers,subscription and expansion fixtures. No candidate source/test edits by reviewer.

Fixture adaptation review:
- Expansion fixture writes the identity of the exact broker it spawned before verified explicit-endpoint clients connect; old identity-bypass fixture no longer fails for an unrelated reason.
- Subscription tests preserve cases but update obsolete new-owner/reacquire expectations to prompt HOLD, no upstream forwarding before ACK and existing-owner continuation.
- Reviewed helper3501e78a7d2be3e6813da6b907eebf9b3a02592cc1db05335a346cba96a84cfb, subscription fixturec282086aaaf9a6e6841ad54b4a81ed52212977d70ebdfb8fdcd20827cead8d3d, expansion fixturee2edc466caaab897fcd14d15e129215b61a54f965ff99aa85643c1cb4f097691.
- Opt-in helper checks exclusive sandbox/TMPDIR relation, recorded script identity and Unix endpoint inside private TMPDIR, sends ordinary broker/shutdown with finite socket wait, compares unchanged recorded metadata then unlinks only that private test record. No signals or product-state recovery is added.
- This helper is safe only for the serial/private sandbox scope supplied by run-upstream.py(--test-concurrency=1). Its global afterEach scan must not be used for parallel test files sharing that state root. Socket closure/private metadata deletion alone is not proof every backend process exited; final process receipts remain necessary.

Owner full-suite evidence, distinct from independent runs:
Read evidence/full-final receipt126tests125pass1fail exit1. Sole remaining failure is old setup assertion sessionRuntime.mode expected direct versus actual shared. That expectation conflicts with the separately approved fresh-auth-probe semantics, which now starts a shared broker. Reported to owner for explicit fixture adaptation and preservation of failing evidence. A subsequent full suite was still in progress while this report was prepared; no claim of126green is made here and no full suite rerun was performed by reviewer.

Limits:
- Debt means unconfirmed upstream subscription release. Valid ACK does NOT prove physical MCP/descendant exit, absence of active background work, available global capacity or future peak reservation. Normal backend unload delay can retain processes after ACK.
- Existing same-socket continuation/internal subagent/tool fanout remains outside the independent-admission HOLD bound. All new resources are not globally capped.
- Malformed/error/hung releases intentionally hold indefinitely without guessing cleanup complete; operator reconciliation may be required. No real0.162 release/error/process-lifecycle acceptance was run.
- Additional provisional-resume, skipped-queued and nested late-child debt combinations are chiefly statically reviewed/prior-upstream paths, not all separate independent VMcases.
- Local package preparation by owner is ongoing at unchanged published head32dce1e; this report does not attest a future package/commit/CI or deploy. No network/HWwork/publication/unknown process action occurred.

Supporting logs: vm.tap,vm.stderr,socket.tap,socket.stderr,socket-env.json,socket-exit.json,socket-receipts/*.json,verification.json.

