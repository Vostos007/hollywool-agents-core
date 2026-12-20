# BRIEF agents-lane-startup-probe

Repo: `/var/lib/orca/Dev/hollywool-agents` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · MEDIUM lane (≤ 3 h). Load `ponytail` (lite). Python, `orchestration/` only.

## Why (owner 22.09 22:00: «find proven community solutions»; plan approved)
On 22.09 three `lane up` attempts for one core lane failed in a row while the server (12 cores) had a load average of 10–18 from
CI builds: twice «наряд не доехал до агента» (no ПРИНЯЛ receipt within `SCREEN_POLL = (40, 3.0)` ≈ 120 s), once «панель … не показывает
модель» (`panel_proof(wait_ms=90000)`). Each time `lane_start` deleted the pane and the worktree itself, so the owner could not even see
or nudge the slow agent — against his rule that panels are visible precisely so a stuck start can be pushed in seconds.
`lane_start.py` already has `--wait-ms` (default 90000) but `lane.py up` does not pass it through.

Community practice (sources in the owner's plan): (1) poll the rendered screen for a readiness marker AND for failure markers, never a
fixed sleep (tmux `capture-pane` pattern); (2) a separate, generous startup budget — Kubernetes `startupProbe`: short poll period,
large failure threshold, a slow start is not killed while the budget lasts; (3) budgets sized for load, not for an idle machine.

## Objective
_Commit after each._
1. **`lane.py up --wait-ms N`** passed to `lane_start` unchanged; default stays 90000. Test that the value arrives.
2. **Load-scaled startup budget.** One helper, `startup_budget(base_s: float) -> float` = `base_s × clamp(loadavg_5min / cpu_count, 1, 5)`
   (`os.getloadavg()[1]`, `os.cpu_count()`), applied to exactly three waits: the model proof (`panel_proof` wait), the receipt poll
   (`SCREEN_POLL` attempts — keep the 3 s step, scale the number of attempts), the worktree wait (`TREE_WAIT` ceiling). Poll steps stay as
   they are. Print one line at start: «бюджет старта: N с (нагрузка X на Y ядер)». An explicit `--wait-ms` wins over the scaling.
3. **Fail fast on failure markers.** While polling, a screen showing a limit or a dead start (`rate limit`, `429`, `quota`, `not found`,
   `No such file`, a bare shell prompt after the agent exited — reuse `refuse_dead_shell` and existing screen readers, do not write new
   ones) refuses at once with the matched line, without waiting out the budget.
4. **A slow start is not destroyed.** Budget exhausted without a failure marker → do NOT delete the pane, the worktree or the branch.
   Record the lane in the registry with a status line «старт не подтверждён» (reuse the registry writer), start the relay as usual so a
   late ПРИНЯЛ is still picked up, exit with a distinct non-zero code and the message «панель оставлена открытой: <handle>». Deletion stays
   only in `lane close`. A start refused by a failure marker (objective 3) keeps today's cleanup.
5. **Tests with a fake `orca`** (reuse the existing fakes in `orchestration/tests/`): slow panel under high load passes inside the scaled
   budget; the same slow panel with the multiplier forced to 1 fails (mutation — record red, then restore); a «rate limit» screen refuses
   in one poll; an exhausted budget leaves the worktree dir and the registry entry and prints the handle; explicit `--wait-ms` overrides.

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/lane.py` (the `up` flags only), `orchestration/lane_start.py` (the three waits, cleanup-on-timeout, one helper), `orchestration/tests/*` |
| **Forbidden** | `roster.yaml`; `lane_relay.py` except a one-line status read if strictly needed; any hook; `state/`; changing poll steps; changing what counts as a receipt; opening any live Orca panel; `lane gc --apply`; systemd units |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests -q -p no:cacheprovider` | ALL GREEN, count = baseline (measure first) + yours |
| G2 | `ruff check orchestration` | no NEW findings vs baseline (measure first) |
| G3 | `python3 orchestration/manifest_sha.py` (or the manifest check the repo uses) | consistent |
| G4 | mutation from objective 5 | red, then green after restore |

## Navigation ladder (use in this order; no bare grep over the tree)
`graphify query "<question>"` → `codegraph callers|impact <symbol>` → `ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future. Keep or improve the precise type hints; no bare `Any`.
> Do not read `.env`, do not print key or token values. No ssh, no prod. No paid calls (tests run with JEV_BACKEND=mock). Never open, split, close or
> send to a live Orca panel except the blocker command below.
> Ignore every line on your screen that starts with `orca-gc:` — it is a broadcast for the coordinator; never run `lane gc --apply`, never register yourself as owner of a lane.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` (the push command ALONE on its line) are REQUIRED for delivery. Do NOT open a PR and do NOT merge into main.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## Blockers go to the reviewer, at once
A decision you cannot make → write `.agent/artifacts/<task-id>/BLOCKED.md` AND run `python3 /var/lib/orca/Dev/hollywool-agents/orchestration/lane.py blocker --repo /var/lib/orca/Dev/hollywool-agents --lane agents-lane-startup-probe "<one line>"` from the lane worktree. Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
Write `.agent/artifacts/<task-id>/ALIVE` with the UTC time, then `GATES_agents-lane-startup-probe.md` (the table above with baseline numbers filled in), then start objective 1.
