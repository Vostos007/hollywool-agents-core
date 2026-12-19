# 0008. Track source distribution separately from test execution

Status — proposed in #923, 2026-12-16.

The baseline is 7bdd5635692216758c6c71e091e9d3c4fec1a6ec. At the start 109 of 1,239 paths matched published originals. A total of 1,130 were private. The target allows 123. A missing baseline path stays in the numerator and prevents completion. Also measure the current tree so growth cannot hide new private work.

## Decisions after the two Opus interviews

1. Reconcile the reviewed mapping against the public commit, modes and blobs. Rank packages by private paths. Review each package as a unit. Treat the 100 rights reviews, 64 infrastructure files and 24 raw archives as unresolved classifications. At least 65 of those 188 require a safe solution even if all other work succeeds. Keep licensed material, credentials and private data protected regardless of the target.
2. Start with exact, independent suites. Verify test inputs and hosted job before local exclusion. A scheduled memory run cannot prove a different package. Keep the 24-hour bound. Extending to seven days before observing environment drift could suppress real failures.
3. For the next batches, separate reusable logic from private adapters in orchestration and hw-run. Keep integration tests local. Independently review the complete export and validate a fresh public checkout before updating the private lock. A similar filename alone confers no credit.
4. Reconcile the last 30 revisions before broadening credit. Reject stale, missing and altered inputs. Disable a package on one incorrect credit. Compare CPU seconds and peak memory on matched workloads at the same revision. Report queue delay separately. The two-night difference is descriptive only.

## Recovery

Revert a package credit change to restore private execution. Roll back exports through a new reviewed snapshot from the current public parent. Do not rewrite history. A new snapshot cannot retract a disclosure.

## Initial package boundary

Retain the public_memory module path to preserve baseline identity. Wrapper
tests load scripts by file path. Their two sibling pytest configurations have
separate reviewed hashes because their environment setup differs. The wrappers
do not consume the differing agent-home and GC settings. The hosted push runs
all public suites. The scheduled job covers only memory. Neither a matching
test name nor a schedule grants wrapper credit. One failed package keeps its
own tests local. An empty shard retains its last package.

Wrapper credit expires 24 hours after the pinned successful push. A scheduled
memory run cannot extend it. Until another reviewed publication, subsequent
nights run the wrappers locally. New import candidates in either script
directory also restore local execution.

The private install conftest is pinned separately. Shared scripts must match
including the lazily imported courier module. The unused synthetic courier
data has separate reviewed pins. New private conftests in test roots and
standard-library, pytest or YAML names at the checked import roots restore
local execution. This does not certify the entire Python environment.
