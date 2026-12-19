# Multi-orchestrator installation: wave A

## Goal and scope
Install the existing guardrails for Claude, Codex and Antigravity, without modifying foreign hook entries. Tests use isolated homes; no live installation or external binary inspection.

## Ordered slices and checks
1. Bootstrap links both deny-dangerous files; isolated bootstrap tests pass.
2. Register the requested Claude/Codex/Antigravity hooks with resilient commands, stale-path updates, backups, idempotency and selective restore; cover the public merge/restore and settings paths in isolated tests.
3. Antigravity instructions participate in Phase A with the 12,000-character limit; check and sync pass within the limit and fail above it.
4. Update manifest provenance and run repository checks and affected tests.

## Out of scope
Live installation, external binary inspection, push and merge.

## Open questions
Native Antigravity loading remains unverified by an actual application session; the specified schema is the input contract for this task.
