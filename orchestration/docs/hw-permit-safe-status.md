# Read-only safe permit diagnostics

`python orchestration/hw_permit.py status --safe-json` adds an opt-in,
bounded, whitelist-only observation. Legacy `status` and `status --json`
remain unchanged: they can prune stale metadata and expose raw command/token
fields. Do not use legacy output as a read-only, shareable diagnostic.

Safe mode never creates, deletes or locks permit records. It does not expose
commands, cwd, reservation tokens, arbitrary owner strings or filenames.
Malformed, inaccessible, nonregular and symlink records remain unknown or
incomplete. It accepts records up to 16 KiB; a bounded read may include one
extra byte to detect concurrent growth. It processes at most 256 directory
entries per collection and fetches one additional entry to detect truncation,
plus at most 128 configured held slots per kind. These are diagnostic bounds,
not new admission limits; excess sets `incomplete`.

The JSON is advisory, not atomic. PID liveness does not prove the process
holds a lock or owns a Task/Run. Missing records do not prove free capacity.
The explicit occupancy/ownership flags remain false. Resource values are
legacy observations, NOT effective ancestor-aware capacity. The numeric
`ci_job_slots_annotation` is scoped by `ci_job_slots_scope` to
`repo_limited_any_free_slot`: it counts the configured tests slots a CI-job
run may occupy, any free one, subject to the module's per-repository limit,
which this view cannot observe per repo; it is NOT a hostwide CI limit or
enforcement, and it does not identify which slot is held. All configured
held slots remain visible, regardless of this annotation. Consumers must
not infer free capacity from the annotation; no universal admission
guarantee is claimed.

## Evidence and limitations

The adjacent evidence manifest pins baseline, all evaluator/criteria versions
and all three candidates. C1 passed visible tests but was independently rejected on an
overflow holdout; C2 fixes that boundary without relaxing the evaluator.
Five repeated deterministic fixture pairs are mechanism evidence only,
not independent samples proving latency or throughput improvement.

All three existing permit test files were retained byte-identically:
91 tests passed on baseline, 91 on C2 and 91 on C3, with no timeout, skipped case or
surviving test-owned process. The dedicated test file retains the 11 protected
mechanism checks, independently found overflow regression and simultaneous
slot0+slot1 consumer-scope regression. C3 supersedes C2 only to make annotation
scope explicit in the new JSON; the earlier blanket global-one-CI premise
was corrected using primary live evidence, not silently erased. This is
focused regression evidence, not a claim that whole-repository CI ran.

Admission, memory limits, CPU PSI policy, reservation/claim/reentrancy,
priority and scheduling fairness are unchanged. Original C2 acceptance remains
historical under its earlier narrow schema; it is superseded, not rewritten.
The known max-only memory
observation and lack of enforced same-class FIFO are not fixed here.

## Integration and rollback

Normal source review and CI apply. No live installation is authorized by
this document; runtime adoption needs the current owner's reversible
installation/readback and actual safe-mode consumer evidence. Rollback is
the normal source revert; permit state does not need migration or cleanup.
Retain active owners and never stop other jobs to test diagnostics.

Whole-system acceptance remains the canonical TruthSource queue contract's
independent end-to-end checks and subsequent 24-hour real-use window,
including night. An offline candidate is not that acceptance. No second
scheduler or daemon is introduced.

Methodology source: [Karpathy autoresearch](https://github.com/karpathy/autoresearch).
We transfer immutable evaluation and keep/reject discipline, not its
single-GPU training objective, indefinite loop or process-killing rules.
