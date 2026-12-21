# BRIEF agents-reviewer-seconds

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · SMALL lane (≤ 2 h). Load `ponytail` (lite). Python.

## Why (owner 23.09: «следи чтобы проверяторы не висели минутами и использовали Jev для того чтобы проверять за секунды»)
Evidence, lane core-expiry-extend (Hollywool-BITRIX, 23.09): Jev screened the diff in seconds ($0.0006, 5 suspicious hunks), but the
reviewer (sol) spent ~5 min, ~3 of them re-running the WHOLE unit + integration suites. Cause is in our tool, not the model:
1. `orchestration/jev/review_plan.py::_parse_result_md` copies the worker's full gate commands (from `Reproduce:`) into `must_run`,
   and REVIEW_ORDER in `orchestration/lane_start.py` (~1735) tells the reviewer to run `must_run` — which contradicts
   REVIEWER_SPEED_ORDER («полный набор гейтов НЕ повторяй»). The coordinator re-runs the full suites anyway.
2. `plan()` counts test and doc lines toward `FOCUSED_MAX_LINES`, so a 911-line diff (mostly tests) became `full` / 25 min.
3. Nobody notices a reviewer that runs past its budget.

## Objective
_Commit after each._
1. **must_run = the decisive, narrow gate.** In `review_plan.py`: a `must_run` command that runs a whole test directory
   (pytest target is a directory such as `tests/unit`, `tests/integration`, `orchestration/tests`, `install/tests`, or no target)
   is replaced by `pytest <the test files changed in the diff> -q -p no:cacheprovider` (keep the original interpreter prefix,
   e.g. `.venv/bin/python -m pytest`; keep flags like `--ignore`). Non-pytest gates (ruff, selftests) stay as they are.
   No changed test files → keep the original command. The plan prints one line: `полный набор перепрогоняет координатор`.
2. **Size = production lines.** `_parse_diff_stat`/`plan`: lines in files under `tests/`, `*/tests/`, `docs/`, `*.md` do not count
   toward LIGHT/FOCUSED thresholds (files still listed; sensitive-path rule unchanged — it still sees every file).
3. **Budgets in minutes that match seconds-level screening:** LIGHT 2, FOCUSED 5, FULL 10. REVIEW_ORDER text: reviewer reads only
   the plan's hunks (+ their tests) in light/focused, runs `must_run` and one control mutation, nothing else.
4. **Overrun alarm.** `orchestration/lane_relay.py`: when `ПРОВЕРКА.ПРИНЯЛ` exists and no reviewer verdict appears within the plan's
   `budget_minutes`, send the coordinator ONE line `проверяющий <model> полосы <lane> превысил бюджет N мин` plus the last 5
   non-empty lines of the reviewer's screen (reuse the relay's existing screen-read and coordinator-send helpers), then once more
   at 2× budget. Never kill or restart the reviewer.
5. Tests (`orchestration/tests/`): directory gate → changed test files; no changed tests → unchanged; ruff gate untouched;
   911-line diff with 800 test lines → `focused`; budgets; relay alarm fires once at budget and once at 2×, not before (fake clock,
   fake orca). Mutations: (i) restore the directory command → test red; (ii) count test lines again → size test red.

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/jev/review_plan.py`, `orchestration/lane_start.py` (REVIEW_ORDER text only), `orchestration/lane_relay.py`, `orchestration/tests/*` |
| **Forbidden** | paid Jev calls in tests; `lane gc --apply`; any live Orca panel except the commands below; other repos |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider` | ALL GREEN, count = baseline (measure first) + yours |
| G2 | mutations (i), (ii) | red, then green after restore |

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod. No paid calls. Never open, split, close or
> send to a live Orca panel except the commands below.
> Ignore every line on your screen that starts with `orca-gc:`; never run `lane gc --apply`, never register yourself as owner of a lane.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` (the push command ALONE on its line) are REQUIRED for delivery. Do NOT open a PR and do NOT merge into main.
> Do not commit `.agent/` (it is gitignored).

## Delivery and blockers
Deliver = RESULT.md + commit + push, then run exactly:
`python3 <repo-root>/orchestration/lane.py review --lane agents-reviewer-seconds --repo <repo-root>`
A decision you cannot make → `.agent/artifacts/<task-id>/BLOCKED.md`, then the same command. Never stop silently.

## First action: ALIVE
Write `.agent/artifacts/<task-id>/ALIVE` with the UTC time, then `GATES_agents-reviewer-seconds.md` with baselines, then objective 1.
