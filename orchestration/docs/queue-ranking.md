# Staged run-scoped queue decision

> **Историческая справка.** Полосы, relay, `lane up` и контроллер слияния сняты 28.10.2026 по решению владельца; описанное ниже про них больше не работает. Процесс - ECC: ветка, PR, check, ревью Codex, `gh pr merge`.

Contract: TruthSource unified-work-queue.md, revision 9f5229ea60b6ef3ab0c04b31f147e44a9f96309b.

This is an opt-in coordinator decision boundary, not a scheduler or a global
queue. Native Task/Dispatch/Run and lane registry ownership remain authoritative.
No native schema, task state, permissions, capacity reservation, or existing
delivery/retry semantics are changed.

## Invocation

- lane queue-plan --run RUN_ID --facts observations.json
- lane dispatch-retry --lane EXISTING_LANE --retry-request ORIGINAL_UUID
  --queue-facts observations.json

The first command only reads a fresh native task-list. The second adds a
conservative ranking guard before the existing retry request journal and native
worker-start. Its existing caller, Task, Run, Dispatch, terminal incarnation,
worktree, and binding guards still apply. Durable created/bound replay completes
the original operation without a new admission. Use the original UUID; never
mint a replacement for an unknown outcome.

## Observation schema (version 1)

The JSON envelope contains schema=1, run_id, observed_at (UTC epoch seconds),
source (the exact coordinator evidence reference), max_fast_streak (a positive
finite integer selected and recorded by the coordination owner before use),
fast_completions, and tasks keyed by native Task ID.

Each unfinished Task needs its exact current status and observations:
- risk: ordinary or confirmed_incident; unknown prevents any admission
- priority: P0 through P3, preserving the established impact decision
- deadline: real UTC epoch deadline or null; coordinator resolves conflicting
  deadline versus remaining-work evidence before submitting the projection
- ready_since: UTC epoch; never rewrite it merely because the queue is refreshed
- started, finish_small, short_useful: explicit booleans; finish_small requires
  started plus observed small remaining work, not a percentage guessed from prose
- unblocks_started: distinct existing, unfinished started Task IDs whose native
  deps explicitly reference this candidate Task ID
- hold: false only after checking existing HOLD/owner instructions
- permission: allowed only for an already-authorized next action
- capacity: available only after checking current worker/reviewer/CI budgets and
  existing resource gates; missing estimates are not zero
- blocker_resolved: true only after observing the actual blocker change for a
  blocked/failed task; this never clears its native state or dependencies

All observations must be checked together within 60 seconds of decision time.
source references the evidence used for these observations. It is not an
authorization token, cryptographic proof, or a replacement for native gates.
This first slice does not automatically extract/verify external evidence or
populate these fields from task prose. An authorized coordinator must supply
verified observations. Unknowns remain unknown; do not manufacture facts to
make admission pass.

fast_completions is the actual consecutive tail of fast completions, oldest
first, including both finish_small and short_useful. Each event has task, kind,
completed_at (UTC epoch), and source (acceptance/evidence reference). Native
Task status must confirm completion; events must be unique and time-ordered.
A non-fast completion or actual progress on the aged task resets the observed
tail. This file is a disposable projection, not another mutable task/history DB.

The order is confirmed incident, established priority, real deadline, then
finish-small, unblock multiple started tasks, short useful work, and ready age.
A bounded fast streak promotes the oldest comparable ready task at the next
safe choice. Higher incident/priority/deadline and dependency exceptions remain.
Ties preserve native input order. Blocked, active and closed records are separate.
Native cancellation (failed with result=cancelled) is a closed tombstone, not a
retry candidate or an unblocking target.
Active work is never automatically interrupted: a confirmed higher-risk arrival
returns safe_handoff_required; ordinary arrivals return keep_active.

## Remaining activation gates

This is run-scoped and opt-in, not an installed full-system default or an
automatic blocked-event consumer. A real coordinator must adopt the observation
producer and native invocation path; cross-Run completeness and global resource
evidence remain coordinator responsibilities. Independent review, exact-head CI,
composed installation review, a genuine-caller behavioral test, and full
end-to-end acceptance are separate gates. This code alone starts no 24-hour
acceptance window and cannot close the original rollout goal.


## Native observation enrollment (staged, admission remains blocked)

A Task may explicitly opt in through spec.queue_policy or a structured result.queue_enrollment
with a policy object. Policy schema 1 requires enabled=true and a positive max_fast_streak.
Result enrollment is bound to its Task, Run, current coordinator handle and incarnation;
it includes a source and observed_at. It does not expire just because the observation ages,
but changed ownership requires explicit reconciliation. Existing result evidence is never rewritten
by the reader. No native enrollment writer is included in this stage.

Fresh result.queue_observation additionally binds current native status and expires after 60 seconds.
The projection copies only ranking observations. Permission and capacity remain UNKNOWN:
enrollment cannot grant either. Completed-task classification that cannot be proved also blocks.
Native cancellation tombstones remain authoritative.

An enrolled dispatch-retry now checks this projection even without --queue-facts, before journaling
or starting a worker. Existing created/bound replay recovery remains unchanged. Read-only inspection:
lane queue-plan --run RUN --native-task TASK --repo REPO.
An unenrolled task reports not_enrolled; that is not adoption or permission to launch.
This stage does not claim default activation or a live authorized launch. The verified authorization
and atomic capacity producer, metadata-only consumption acceptance, and coordinator adoption remain open.
