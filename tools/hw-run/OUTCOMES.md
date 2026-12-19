# Owner feedback and delayed effects

[Release](#release) · [Evidence](#evidence) · [Review](#review) · [Replay](#replay) · [Inventory](#inventory)

## Release

The project coordinator uses the existing task ID. After checking the actual
deployed artifact, record one public-safe description in the owner's language.
Use the lowercase short repository name as project slug across sessions (aliases do not match job receipts), a globally unique release
ID, the deployed SHA, and the actual UTC deployment time. Capture the change,
where to see it, expected benefit, target per defined population, a guard
with an upper limit, and days to the first business review. The date starts
a review. Late evidence has no expiry. For example, use the return period
for color complaints and compare similar sets of orders by device and date.
Make counts and denominators available in the linked source. Never convert
a small sample or an empty interval into proof of improvement.

Example input for `hw-run outcomes record < private-release.json`

```json
{"kind":"release","id":"shop-gallery-21","project":"shop","task":"gallery-21","sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","at":"2026-01-01T10:00:00Z","title":"Gallery","artifact":"Product page, gallery","benefit":"Fewer color returns","metric":"Color returns per 1000 delivered orders","direction":"lower","threshold":5,"guard":"p95 load ms","ceiling":1500,"days":30,"risk":true}
```

## Evidence

On the next turn or in a new session use `hw-run outcomes history shop` and
`hw-run outcomes report`. Record only verified source events, with an opaque
source receipt ID and the event time. The ledger adds the recording time.
Keep originals in their authorized systems. Never copy raw chats, tickets,
contact information or private URLs. Do not infer the affected version just
from proximity. Examples for the same intake, one JSON object per call

```jsonl
{"kind":"unassigned","id":"ticket-34","project":"shop","source":"customer","reason":"color","at":"2026-01-20T13:00:00Z"}
{"kind":"link","id":"trace-21","project":"shop","signal":"ticket-34","target":"shop-gallery-21","at":"2026-02-20T10:00:00Z"}
{"kind":"measure","id":"week-4","project":"shop","target":"shop-gallery-21","stage":"after","confirmed":true,"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","at":"2026-02-01T10:00:00Z","value":7,"guard":1350}
```

Use a link only after locating the affected version. With a known target use
`signal` plus `target` instead of `unassigned`. Supported sources are customer,
staff, owner and monitor. Reasons are color, speed, bug, question, correction,
reopened and other. A signal triggers investigation, never blame. Distinct job
returns are derived automatically only for an unambiguous project/task match.
The existing night feedback report lists attention items and unresolved counts.

## Review

For an explicit decision on one identified result, the coordinator pipes
the verified owner turn into `hw-run outcomes chat PROJECT TARGET TURN_ID UTC`.
Only exact standalone decisions match. Do not feed quotes or automated turns.
The command stores a digest of the reference and an enum, never the text.
Input provenance is the coordinator's responsibility. No background transcript
or support system access is assumed.

Before opening a board, log the independent blind assessment as a `prediction`
with source `judge`, target and verdict (accept, partial, return or unknown).
Keep the judge away from owner answers. Run `hw-run outcomes board BATCH` with
a new slug. Use the existing [private receiver](../decision-board/README.md)
with the returned directory's board.html and its receiver subdirectory as
state. Only the owner should receive the private link. Keep the original
HTML and private batch for late readback. The report reads the matching
revision directly. Comments remain in the receiver. Review conflicting boards with the same evidence offset
manually because receiver rows do not carry timestamps across boards. A chat decision
made after a board was issued takes precedence over that board, even if an
answer is submitted later. Check the original receipts when channels disagree,
and obtain the current decision from the next owner interaction. An abstention
does not retract a previous decision.
Blind agreement excludes partial and unavailable pairs. Check for both
classes and inspect misses. Risk enrichment precludes population estimates.
No rating promotes a policy, selects a model or authorizes a merge.

## Replay

For a confirmed failure use `hw-run outcomes regression TARGET PRIVATE_DIR`
with before and after measures on distinct versions. Add a later fix measure
after live verification. This generates a frozen numeric replay. Connect
check_value to a fresh measurement in the product tests to monitor future
behavior. Use hw_outcome_regression.py --help for publication. It prepares
the same files in an isolated worktree and opens a draft only on explicit
publication of the exact reviewed commit. Review disclosure of measurements
first. Keep normal hooks, independent review, CI and release checks.

## Inventory

The existing nightly follow-up in `~/Dev/hollywool-agents` refreshes
`outcomes/portfolio.md` when the private outcomes directory exists. It checks only
the Dev catalogue and checkout structure. Unchanged snapshots are left
alone. A change retains one private `portfolio.previous.md` copy.
The report flags a failed refresh. No project is edited or activated.

Run `hw-run outcomes portfolio ~/Dev` into a new private Markdown artifact.
Review the index after each delivery. Update a project's existing overview,
contents, change history, unresolved findings and source links with its
maintainer. Treat clones, fixtures and paused projects as inventory only.
The inventory does not imply live verification. Keep the private outcomes
directory under the hw-run state root with its original permissions. Back
it up before deployment. Roll back the launcher via hw-update, retaining
receipts. At 16 MiB history writes fail closed pending archival.

## Design evidence

- [Microsoft ExP](https://www.microsoft.com/en-us/research/group/experimentation-platform-exp/articles/patterns-of-trustworthy-experimentation-during-experiment-stage) tracks guardrails and date segments to detect short-lived gains.
- [Anthropic](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents) combines deterministic grading with human calibration and production-derived cases.
- [Google SRE](https://sre.google/workbook/postmortem-culture/) assigns follow-up ownership and tracks recurrence in existing issue systems.

## Session handoff

The coordinator runs `hw-run outcomes brief` before asking anyone to recall
a result. Pass words from the artifact name, benefit, project or metric to
narrow it. The daily report includes only three priorities. Use the private
history to investigate the rest. Tell the owner briefly what changed, why it
matters and whether a decision is needed. Leave technical details in receipts.
If a receiver batch is damaged, preserve it and restore the original private
files from a verified backup before recording predictions. Do not repair
a historical batch by rebuilding it with the latest template.

Newly logged concerns require a fresh look even when the underlying incident
predates an acceptance. A decision made before a concern was
recorded or linked cannot clear it, even if the decision arrives afterwards.
The next card shows the reason for the renewed review. A partial or returned
result can be revisited through chat or as a new verified release.
Job figures cover only the bounded score history. Orphaned job feedback is
reported separately. An interrupted board build can leave an unpublished
.pending-* directory outside boards. Preserve it for diagnosis. It cannot
issue a receipt and does not prevent new assessments.
