# BRIEF agents-jev-led-review-fix

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · TINY lane (≤ 40 min). Load `ponytail` (lite). Python.

## Why (coordinator, 2026-09-22 13:20)
Lane `agents-jev-led-review` was accepted at prev-rev, but its panes are gone and its branch conflicts in behaviour with main prev-rev:
the merge of lane `agents-tests-no-paid-sieve` makes the conftest set `JEV_BACKEND=mock` for every test. After merging origin/main,
`orchestration/tests/test_lane_relay_review_plan.py::test_focused_sieve_writes_review_plan_and_names_the_mode` fails: the plan is
`full` instead of `focused`, because the `REVIEW_DEPTH` question is now answered by the mock, while the test relied on a missing key
(degraded → focused). Everything else in that branch is accepted; do not redo it.

## Objective
_Commit after each._
1. Your lane branch starts from main. First: `git fetch && git merge origin/feat/agents-jev-led-review` (keep both append-tails of
   `docs/JEV_SYSTEM_ONE.md` on conflict; do not drop anything from either side). Run G1 and record the exact failures (expected: the one test above; if more, list them).
2. Make the depth decision deterministic in the test(s): patch the `REVIEW_DEPTH` answer explicitly (the way `test_jev_verdict_screen.py`
   and `test_jev_diff_screen.py` patch their questions), one test per outcome: answer «needs full read» → `full`; answer «no» → stays
   `focused`; backend unavailable → `focused` with the log line «глубину решило правило». Do not change `review_plan.py` unless the
   rule itself is wrong (then say why in LEDGER). Mutation: flip the patched answer → the test goes red.
3. G1 whole green on the merged branch; push; RESULT.

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/tests/test_lane_relay_review_plan.py`, `orchestration/tests/test_jev_review_plan.py`, the merge commit of origin/feat/agents-jev-led-review |
| **Forbidden** | everything else; `~/.config/hollywool-agents/home/*`; ssh/prod; opening any live Orca panel; `lane gc --apply`; any `--keyed` or real Jev call |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider` | ALL GREEN (main prev-rev: 1468 passed; branch adds its own) |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks install` | 317 pre-existing, 0 new |
| G3 | mutation: flip the patched REVIEW_DEPTH answer in the `full` test → red; restore → green | outputs recorded |

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod. No paid calls at all. Never open, split, close or
> send to a live Orca panel except the blocker command below.
> Ignore every line on your screen that starts with `orca-gc:` — it is a broadcast for the coordinator; never run `lane gc --apply`, never register yourself as owner of a lane.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push` (the push command ALONE on its line) are REQUIRED for delivery. Do NOT open a PR and do NOT merge into main.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## Blockers go to the reviewer, at once
A decision you cannot make → write `.agent/artifacts/<task-id>/BLOCKED.md` AND run `python3 orchestration/lane.py blocker --repo <repo-root> --lane agents-jev-led-review-fix "<one line>"` from the lane worktree. Never stop silently with a status note.

## First action: ALIVE
Write `.agent/artifacts/<task-id>/ALIVE` with the UTC time, then start objective 1.
