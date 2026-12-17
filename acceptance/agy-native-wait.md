# AGY native Courier pilot acceptance

The primary and fallback Couriers use `run_command` only. Their start command opts into `--agy-courier-once`. The token is the child's native conversation ID, not the forwarded job owner or task ID. The private reservation stores only a digest of the original request before parsing. It is not a receipt and must outlive the child. Do not remove it while that child can issue commands.

[AWS Builders Library: Making retries safe with idempotent APIs](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/) distinguishes a retry of the same caller intent from the same token sent with changed parameters. Here neither repeat dispatches. A changed intent gets a separate refusal. Reservation and worker launch are not a single transaction: if the wrapper dies between them, the child stops rather than risking a second launch. Recover only from a verified original receipt, not from a task ID, workdir, or busy ID.

## Coordinator checks in fresh native sessions

Use an isolated test state and a job that runs long enough to cross both the 10-second foreground window and the first 15-second wrapper poll. Save the original tool history; do not infer completion from an exit code or from the Courier's summary.

| Scenario | Required evidence |
| --- | --- |
| One child repeats the start call | Exactly one worker launch. The repeat has no job ID. Changed args in the same child get `agy_start_intent_mismatch`; the original args are not echoed. |
| Separate child legitimately retries the task after the first job ends | The second child is not blocked by the first child's reservation. Core ownership and folder rules still apply. |
| Wait returns async | No new native operation while that handle is pending. The native `SYSTEM_MESSAGE` for it includes the wrapper stdout. Only matching `job_id` and boolean `final: true` permit filtered `result` then `record`, once each. |
| Start or wait has a stale or incomplete notification | A prior handle with the right job ID and `final: true`, the active handle with a different job ID, and an exit code without wrapper stdout are not receipts. A stale notice does not interrupt the active wait. If final stdout is confirmed lost or the deadline expires, the Courier reports incomplete and does not start, fetch or record an unverified job. |
| Resume with a verified receipt and no pending operation | Only `resume JOB_ID`, with the original role and deadline. No `start`, ownership transfer or duplicate record. |

Unit tests exercise the guard with fake worker processes. The role contract and simulated polling clock do not verify native notification delivery; that needs the fresh sessions above.
