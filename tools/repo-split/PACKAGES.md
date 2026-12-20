# Offline package transfer

Run the trusted installed script from the private repository root. Supply the
tree ID from the independent offline review and a fresh private destination.

    python3 tools/repo-split/transfer_packages.py HEAD --expect-tree "$REVIEWED_TREE" --output "$NEW_DIR"

The committed candidate defines exact content. Inventory rows only explain
remaining work. Each tools subdirectory or top-level component gets one Git
tree receipt. A transient Git or filesystem error during package assembly
gets one retry after other components. A new invocation starts a fresh build.
Only a complete matching tree produces snapshot/. Keep report.json and
remaining.jsonl private. Never publish the parent directory.

Verified staging exits 0 regardless of private share. For a release, add
`--check-export PREPARED_REPO` and require both audit.json and audited-revision.
Require exit 0. A verified snapshot alone does not establish a successful audit.
Only the oversized finding is informational. Use that exact revision and verify
the prospective public commit tree against the external pin before pushing.
Count distinct unchanged original paths only. Examples and redactions do
not remove their originals from the private count. A missing verified field
means the run failed. No result authorizes publication or replaces audit,
independent review, hosted tests or owner approval.

The denominator includes every tracked leaf, including metadata, links and
submodule entries. Exit 2 indicates a staging or audit error. Use a fresh directory
for each invocation, even after an error.

## Measure publication from a private checkout

Use a fresh public clone and the full commit IDs. Check the reviewed tree against the live public branch separately.

    python3 tools/repo-split/split_impact.py "$BASE_COMMIT" "$(git rev-parse HEAD)" "$PUBLIC_CLONE" "$(git -C "$PUBLIC_CLONE" rev-parse HEAD)" "$(git -C "$PUBLIC_CLONE" rev-parse 'HEAD^{tree}')"

The private report counts the fixed cohort and the current tree separately.
Exit 2 means invalid evidence. Exit 0 means the calculation completed.
Read ready for the source goal only. Use separate results for test coverage and CPU acceptance.

## Whole modules

Run the trusted module_transfer.py in the private checkout. The spec maps each
module to a nonempty roots array of tracked directories and a requires array of
other module names. Include separate test and fixture directories in roots.
Dependencies are declared by the maintainer. Check runtime imports and run all
suites in the isolated snapshot before release.

    python3 tools/repo-split/module_transfer.py "$(git rev-parse HEAD)" "$SPEC" "$FRESH_OUTPUT" "$MODULE"

This generates a proposal for review, including all tracked leaves under every
selected root and transitive dependency. Unknown modules, missing directories,
links and attempts to replace existing examples fail the whole proposal.
The output must be new. It can contain private paths. Review every added blob
including licenses and newly tracked files. Never publish the proposal itself.
Use the normal candidate checks, export audit and independent approval above.

The exported implement and tdd instructions refer to external code-review
and codebase-design skills. Supply these separately in the consuming
environment before use. Exporting text does not install or activate it.

## Recovery after interruption

Use a fresh output directory and pass the interrupted directory with
`--resume-from`. Each atomic report is a hint. Recheck the revision, pin,
source content, modes and Git objects. Rebuild missing groups. Always verify
the final tree and audit the export again. A receipt never grants test credit.

An external scheduler can use split_lease.tick to issue one local invitation.
Claim the token before working. Renew it within 15 minutes. Release after
saving evidence, or use limited for a 30-minute cooldown. A stale claimant
must stop. A blocked group does not block independent groups. After 30 minutes
without a smaller gap, change strategy. Treat missing evidence as pending.
Never infer completion from an agent exit or issue status.

## Routine development and standalone migration

Keep development private. For each eligible project record the private origin, public
destination and last verified public commit/tree in its existing private split configuration
and release evidence. If missing, follow the setup procedure in skills/own/repo-split/SKILL.md before any export. Never infer
permission from a repository name. Keep excluded projects private.

Once per change batch, from the private checkout run the trusted installed source:
`python3 -I "$TOOLS/repo-split/split_impact.py" --batch BASE HEAD PUBLIC_CHECKOUT PUBLIC_COMMIT PUBLIC_TREE`.
TOOLS is the trusted tools directory. Use full commit IDs, the reviewed base, the exact
candidate and an independently verified public pin. Add `--inventory` for standalone work.
Keep JSON private. Review both sides of moves, special files, mappings and removals.
Only changed private paths appear by default. Use --inventory for old differences and
public-only paths. The comparison covers same paths only. Identical bytes do not prove tests ran.

Group eligible modules with tests and synthetic inputs. Use the existing reviewed export,
scanners and preview once per batch. Never publish this report or the private history.
Run portable tests on standard GitHub-hosted public runners. Keep sensitive checks private.
Reuse only verified results for equivalent inputs, dependencies, environment, test set
and trusted workflow. Missing proof keeps private coverage. After merge verify public
main and record actual local minutes avoided separately from files transferred.

### Incremental delivery loop

1. Start at the last verified successful private/public pair. Record commit and tree IDs
   in existing private release evidence. Never advance on a partial run.
   [Nx affected](https://nx.dev/docs/features/ci-features/affected) uses the last
   successful base and includes affected dependents. Include reverse dependents,
   shared inputs and fixtures. Unknown graph or global changes require full coverage.
2. Prepare independent modules in parallel within the host budget. Serialize publication
   per destination, check the base again, and ship one reviewed snapshot per ready batch.
   [Copybara](https://github.com/google/copybara/blob/master/docs/examples.md)
   illustrates revision-based grouping. Never copy private history or commit messages.
3. After delivery, append `--previous-public PREVIOUS_COMMIT PREVIOUS_TREE` to the batch
   command. Compare delivery (added, removed, updated) with the reviewed export delta.
   A missing comparison is unknown. Reconcile unexpected paths before advancing.
   Source changes alone miss mapping-only releases. Preserve prior evidence on failure.
4. Only trusted jobs may write reusable evidence, following the [Bazel cache trust
   model](https://bazel.build/remote/caching). Verify the actual public run before credit.
5. For each process change, open one bounded trial in the existing probe registry.
   Compare similar batches on elapsed time from ready to verified, local runner minutes,
   repeated tests and missed paths. Include queue time. Record failures and replay them
   as regression tests. Retain speedups only with complete coverage and no new exposure.
