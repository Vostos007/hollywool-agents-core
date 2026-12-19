# Independent integration acceptance: release HOLD fourth stage

ACCEPTED for revised staged binary diff55b598e2dccdb9664886778a0a66c9ca9506883be5a927bd76f642e6132135d6 over32dce1eb8a367c9c5b0fdb7979d50c2fd6e27a9e,88changed files. No remaining blocking source/packaging finding. Exact runtime patchd6762dce66820ab2de89da4466a0b6ef2e259ce00d9eb897c0838951b19c855d,broker0748c6b23e779981461cb0c907e20636ee89b17b77024ed70cca3b447d535de1,VMtest19b967a1a819bfe14c688e2494d4fa06b6105ba70343feaa00bc2b5a90306428 remain the independently accepted source bytes.

Source and fixture review:
Broker debt/latest-valid-ACK/preclaim+pre-forward gates and same-owner continuation were reviewed separately in REVIEW.md. Independent14VM and7socketfake runs remain valid, with all recorded socket fixture PID/start-tick identities absent. Current fixture runtime4be083b4870ff7bebc6bbd0243802c0af95e0ee175935010c8f5bd9c10913d21 now explicitly expects shared verified setup identity and unknown auth on config RPC failure. This matches the already-approved auth probe contract, replacing stale direct/false assertions rather than removing coverage. Fake fixturee2f08e23ac0dd07f936afa8bb56ac7d888000cd2d43ab9df735e6e83b496631b adds opt-in PID/start-tick exit-event recording only. Helper3501e78...,subscriptionsc282086... andsocketfixturee2edc46... remain as previously inspected. All original119 upstream cases and7 adapted expansion cases are retained.

Owner full suite independently inspected, NOT rerun:
evidence/final/upstream-receipt.json records126/126,exit0,0skipped,97.23s; raw TAP confirms126pass/0fail/0skip and97126.70255ms. It uses serial--test-concurrency1,fresh private HOME/CODEX_HOME/TMPDIR and fake executable provider.
Journal SHA25645b0a1fc30ce2658c2b0cb2dcfced4d890be0d4a93d8bba86b764e7f33de6965 contains69unique fake-app-server starts and67matching exit callbacks. All69PID/start-tick identities independently rechecked absent. Missing callback mechanisms are22499/1406252 and22606/1406686; no cause inferred. Callback events lack exitcode/cause, so none establishes natural/graceful mechanism. The raw historical field recorded_graceful_exits is correctly qualified in current REPORT as recorded exit events only.
TAP SHA256f73cdfd5e4c9df2c1795b5aecede84904a3a97f102593c1d5d68ac61b0b84dee;receipt166f2f032dd266301eef164598d57516068dddb8870473b30151a2a1a1875d7e. Independent derived full-suite-verification.json is alongside this review. Seven expansion backend start/exit receipts are separate from the69 journaled fake backends.

Fourth-stage builder/integrity:
- Applies release runtime after auth stage, verifies its actual pre/postimage, then installs historical payload before checking/applying exact fixture patch. Ordering correctly handles broker-expansion fixture being an existing payload file.
- Final immutable-tree oracle overlays release runtime+fixtures, preserves original unchanged bytes and checks historical auth/containment snapshots remain unchanged where appropriate.
- CI sixth check reconstructs broker+fixtures from baseline patches, compares postimage snapshots, and executes actual current broker through14VM cases; it creates no OS sockets/subprocesses. Existing46+70/pure6 checks retain their prior data/source bindings.
- Prior manifest sections, historical tracked70/auth inputs and old raw archives were independently compared unchanged. Source/evidence inventories are hash-pinned; copied live/temp socket sandbox data was removed from package. Historical failed/incomplete runs and independent records remain attributed.
- Docs accurately distinguish logical release ACK from actual child exit/global capacity; retain serial-helper scope and native/MCP/live acceptance gaps and safe isolated later acceptance/rollback.

Independent packaging checks:
1. Initial frozen6c74... candidate FAILED fresh-copy12builder with3pass/9ERROR due generated __pycache__/run-upstream.cpython-312.pyc being included in manifest but excluded by copy/Git. This was a real packaging blocker; failure log retained both independently and in package evidence.
2. Corrected55b598... excludes generated cache and adds explicit integrity rejection of __pycache__/pyc. Every current release_hold.files entry independently checked hash-matching and present in Git staged inventory. No reliance on an ignored local cache.
3. Fresh-copy12builder rerun: exit0,12/12 passed,1.170s. Cases include existing/source output preservation, tampering before export and runtime/fixture pre/postimage failures cleaning only new export.
4. Earlier independent6integrity run passed exit0,including46+70+14 and6pureguard cases on identical runtime/fixture/test bytes. After inventory-only correction, the new cache assertion was inspected and its condition independently validated; these unchanged suites were not rerun.
5. Current code/docs/manifest diff checks passed; no unstaged changes. Immutable raw patch/TAP/report whitespace was preserved as data.

Limits:
No new full suite, native Codex, provider/model/MCP/network/HWwork run by reviewer. Logical subscription ACK is not physical cleanup/capacity reservation; internal fanout/other brokers/normal unload-window accumulation are not capped. Test helper global scan remains serial/private-sandbox only and metadata deletion is fixture teardown, not product recovery. A future canary still needs immutable/fresh isolated launch, loaded-byte identity, active/shared output preservation and actual descendant exit before cleanup.
Review acceptance is tied to stagedhash above; eventual commit/CI must be recorded separately. No publication, formal approval, merge or deployment by reviewer. Existing remote review-denial HOLD was not bypassed.

Logs: integration-build-failed-cache.log,integration-build-publishable.log,integration-integrity.log,full-suite-verification.json and earlier independent14+7 evidence alongside this report.

