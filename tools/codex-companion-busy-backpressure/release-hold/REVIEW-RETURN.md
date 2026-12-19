> Superseded local runner harness: FILE-BUDGET.md describes the later explicit
> per-case deadline correction. Broker bytes remain identical. Parent subsequently
> reported admitted31/31 broker,6/6 runner and6 native package checks for this
> preceding version; its full run and910 control both cancelled runtime.test.mjs.
> New file-budget semantic/runner/full checks remain NOT_RUN in this cloud executor.

# Local Codex RETURN follow-up — not published, installed or accepted

Base PR465 commit910d514675da91daf774bf50d0bb9adc49747cb3,
tree1ba4da05a870d704ec66059bc039326c63d70316. Dependency PR464 and its
34-file package are unchanged. Parent supplied the finding summary of private
Codex RETURN b56affe07cd94953ec8db3193a73cd762d2609234a89c5c5dd05f3881eaede27;
full review text was not supplied to this executor. Findings confirmed statically.

## P1 pending creation debt

A subscribing request is registered immediately before its upstream send.
Losing its socket marks its pending outcome unconfirmed before releasing the
busy slot. HOLD covers that obligation, independently of unknown thread IDs.
A valid late success synchronously tracks the subscription/cleanup debt before
retiring the creation. New independent work stays held until the last cleanup
ACK. A confirmed JSON-RPC failure (AppServerClientBase preserves error code and
message in data) settles the creation; existing provisional release debt still
needs its own ACK. Unknown transport/parse failures and malformed success latch
uncertainty, coalesced into one Boolean instead of retaining failed sockets.
There is no automatic timeout, retry, replacement or guessed reclamation.

The same policy covers start/resume/fork/review. Connected pending work retains
ordinary BROKER_BUSY, metadata/control routing is unchanged, and other existing
owners retain their continuation/result paths. The gate is rechecked after the
pre-forward yield. The source VM fixture defers the actual upstream response,
rather than only disconnecting during that yield.

17 new cases join the previous14 (31 total): all4 creation methods hold through
late result and ACK; all4 confirmed protocol failures settle; unknown transport
failure with/without disconnect; missing/non-string result identity; socket error
without close; shared resume with active result; late fork preserves parent;
ordinary connected busy; repeated detached/ACK cycles bounded to one backend.

## P2 runner result

The runner's final exit is the suite exit if nonzero, otherwise1 when a matching
owned PID/start-tick identity remains, including Z. A reused PID is not owned.
The receipt separates suite_exit from final exit. No process is killed by this
change. Six tests execute the actual entry point under pure subprocess/proc
mocks: live, zombie, absent identity, PID reuse and preservation of two failing
suite exits. Their fixtures do not create a process or read a real process stat.

## Verification status and reproducible commands

Normal preflight on this cloud executor: mem_ok:false,
memory_unknown:"cgroup mount hides ancestors"; parent/cgroup headroom unknown.
No admission overrides, substitute gates or direct test execution were used.
RED: NOT_RUN. GREEN: NOT_RUN. Full upstream: NOT_RUN on these bytes.
Previous14/126 and real canaries are historical, not acceptance of this patch.
Only static syntax, patch application/hash correspondence and export packaging
checks may be reported separately after they actually execute.

In an already authorized/admitted isolated executor, run the new31 VM fixture
against the exact910d514 broker with SOURCE_ROOT before/, then candidate after/:

    SOURCE_ROOT=/absolute/before node --test --test-timeout=10000 release-hold.test.mjs
    SOURCE_ROOT=/absolute/after node --test --test-timeout=10000 release-hold.test.mjs

Run six pure runner tests first against its old exact file, then current file:

    COMPANION_UPSTREAM_RUNNER=/absolute/run-upstream-before.py python3 -m unittest discover -s /absolute/cases -p test_upstream_runner.py -v
    COMPANION_UPSTREAM_RUNNER=/absolute/run-upstream-after.py python3 -m unittest discover -s /absolute/cases -p test_upstream_runner.py -v

The first commands must fail for product assertions, not fixture/admission
errors, before accepting green. Then run existing offline package/builder checks
and adapted full upstream suite on the final export through normal admission.
Do not alter workflow/gate thresholds or consume external accounts/services.

## Limits and rollback

Uncertainty is intentionally fail-closed until explicit owned reconciliation.
A received JSON-RPC failure is treated as a confirmed failed request, not proof
of physical descendant exit. ACK still does not prove natural MCP unload.
Responsive event-loop scheduling is required. Existing-owner fanout and other
brokers/direct callers remain outside this per-broker HOLD. No global admission
claim. No source publication, merge, formal approval, install or live action.
Rollback preparation is the unchanged published910d514 branch/source, plus its
exact broker/runner bytes under the separate private before/ test bundle.
