# Explicit per-case deadlines, not a whole-file budget

Local follow-up to Codex RETURN on910d514. No publication/install/live acceptance.
The P1 broker and P2 exit aggregation stay unchanged from the preceding local
candidate (broker SHA2562e32d23fcce8f70baff2f2571acab475dd91ef79d31c99c75ed6dbef92f4587c).

## Diagnosis and evidence boundaries

Parent reports the candidate full upstream run89 PASS/0 assertion failures,
1 runtime.test.mjs cancellation at30002.96ms, suite rc1 and one owned child
remaining before its scoped external supervisor completed cleanup. Parent's
unchanged910d514 control independently cancelled the SAME file at30005.44ms:
86 PASS/0 assertion failures/1 cancelled, rc1,70.316s runner time, no remaining
owned identity. These are partial, non-equivalent test sets, never full passes.

The failed archive libfile_51b1c65b34288191b42fa333b752de81 could not be downloaded:
current official Library helper returned "download failed". No raw URL/alternate
transfer/retry was used. Corrected source SHA256 was supplied by parent as
f45a62c79899691b261e4aad1c1bac79a1cdd36f8611c2eef0cec5bcae0e3808;
we did not obtain bytes or verify that archive. Those failed counts above are
attributed to parent, not our independent reading of that archive.

The existing historical126 PASS TAP is locally present. Its SHA256 is
f73cdfd5e4c9df2c1795b5aecede84904a3a97f102593c1d5d68ac61b0b84dee.
The62 runtime cases sum to65507.323496ms; all individual durations are below
30s (maximum3764.525243ms). The historical receipt used --test-timeout=30000.
This executor is Nodev24.19.0; embedded official FileTest sets this.timeout=null.
Official Nodev22.21.0 FileTest does not reset its inherited timeout. Consequently
the CLI limit is not a portable30s individual-case budget across those versions.
The observed HW file cancellation matches that difference, but the HW binary
version/identity still needs to be recorded by the independent executor.

Primary sources:
https://raw.githubusercontent.com/nodejs/node/v22.21.0/lib/internal/test_runner/runner.js
https://raw.githubusercontent.com/nodejs/node/v24.19.0/lib/internal/test_runner/runner.js
https://nodejs.org/download/release/v24.19.0/docs/api/cli.html#--test-timeout

## Minimal fixture-only correction

with-case-timeout.mjs supplies explicit timeout:30000 to each native test
registration. Existing stricter limits remain strict; a larger/Infinity limit
is capped at30000. Ten upstream default imports point to this fixture wrapper;
all126 registrations, assertions and teardown remain present. Child subtests
inherit their native parent's case limit. No provider/runtime timeout changes.

run-upstream.py removes the CLI --test-timeout that doubles as a file-process
budget on affected Node versions. Before starting it verifies its exact helper
bytes and the bounded import in every top-level test file; old/mismatched exports
are rejected before subprocess launch. Receipt records case_timeout_ms:30000,
file_timeout_ms:null and requires_external_supervisor:true. Suite exit and owned
residual failure remain unchanged. No timeout was increased until green.

The existing admitted external scoped supervisor and its existing aggregate
budget MUST be retained for full runs: do not call the runner unbounded. Native
JS test deadlines cannot preempt blocked spawnSync/CPU or guarantee detached
fixture cleanup. This change does not add a process killer or replace that
supervisor. The independently measured old full run was97.23s; do not invent a
new acceptance ceiling from the new partial run.

## New checks and exact independent commands

Ten pure runner tests preserve the six residual-process cases and add command
budget, missing/changed helper and unbounded-import fail-closed cases. Three
native semantic driver tests verify actual registration of30s/stricter/capped
budgets, three sequential100ms cases with individual250ms limits completing
beyond250ms in aggregate, and a silent case failing at its own50ms deadline.
The two spawned semantic children create no sockets, workers or detached
children and are reaped; each has a5s external spawnSync bound. Their whole
admitted test job still requires the existing external scoped supervisor.

This cloud executor's hw-permit still reports mem_ok:false, "cgroup mount hides
ancestors". New behavioral checks were NOT_RUN here. No before/after or full
success is claimed for these new bytes. Existing parent-reported31/31 broker,
6/6 runner and6 native package results refer only to the preceding candidate.

Within the existing admitted external scoped supervisor, with its unchanged
aggregate deadline and cleanup, execute these commands using the newly built
export (not the old export):

    python3 -m unittest discover -s "$EXPORT/tests/hw-release-hold" -p test_upstream_runner.py -v
    node --test --test-reporter=tap --test-timeout=10000 "$EXPORT/tests/hw-release-hold/case-timeout.test.mjs"
    python3 "$EXPORT/tests/hw-release-hold/run-upstream.py" --source "$EXPORT" --evidence "$FRESH_EVIDENCE"

Expected acceptance: all10 runner cases;3 semantic driver cases (the inner
silent fixture must fail, while its enclosing negative assertion passes); then
all126 upstream cases with no failure/cancellation/skip, suite_exit0, final exit0,
owned_remaining[] before external cleanup. Preserve partial failed logs. An
external cleanup of a remaining identity is failure evidence, never natural exit.
Also rerun normal six package checks and12 builder oracles with the exact
historical derived object available. No replacement commit for a9f46fc is valid.

Rollback and acceptance: the previous private Library candidate archive remains
immutable, including all old source and raw historical receipts. Only local
fixture/runner/manifest tests changed in this follow-up. No commit/push/merge,
formal approval, settings, credentials, HW action or installation occurred.
