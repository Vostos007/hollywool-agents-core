# BRIEF agents-jev-durable-port

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · MEDIUM lane (≤ 3 h). Load `ponytail` (lite). Python.

## Why (owner's decision board, 2026-09-22 09:30)
Two owner branches carry a «durable task state» that never landed: `origin/Vostos007/jev-durable-integration` (10 unique commits:
`orchestration/task_state.py`, `orchestration/docs/TASK_STATE.md`, `docs/JEV_DURABLE_EXECUTION.md`, delivery contract, preserve failed
launches) and `origin/feat/jev-durable-goals` (1 WIP commit, same file + start/close/watch wiring). Meanwhile main got its own durable form
(#68, commit prev-rev «jev: durable state и доставка координатору», unit 3). Owner's verdict: **merge_lane**, with the note «надо решить
проблему потери данных и передачи контекста» — the point is not the branch, it is: (a) a lane must never LOSE what it knows (task, attempt,
handles, decisions, blockers) across restarts, pane rebuilds, model switches; (b) the context must be HANDED OVER when a lane continues
(`lane up --continue`, `lane handoff`, model switch in the same pane) without the coordinator retyping it. Triage evidence:
`orchestration/docs/BRANCH_TRIAGE_2026-09-21.md` rows for both branches.

## Objective
_Commit after each._
1. **Gap map, from reading, before code.** `orchestration/docs/DURABLE_STATE_GAP_2026-09-22.md`: for every field the branches persist
   (list them from `task_state.py` and `TASK_STATE.md`), say where main keeps it today (`state/lanes.json`, `lane_state.py`, relay state
   file, `.agent/artifacts/<task>/`, decisions dir) or «nowhere», and which of the two owner problems (loss / handoff) it serves. Then the
   three concrete loss scenarios seen 21–22.09: pane rebuilt by hand → registry handles stale, shepherd skips; model switched inside the
   pane (grok→agy, glm→muse) → new session has no task context; relay restarted → attempt/verdict binding lost? (verify each against
   main's code: cite file:line; «not lost» is a valid finding). Keep it ≤ 120 lines.
2. **Port only what closes a gap.** From the branches, cherry-pick or re-implement ONLY the pieces the gap map marks «nowhere» and that
   serve loss or handoff; drop what main already has in another form (say so per piece, with the main file:line). Expected shape (adjust
   to the map): one durable per-task record under `.agent/artifacts/<task>/STATE.json` or the existing registry entry (choose the one
   main already writes), holding attempt, handles, model per role, last delivery, last verdict, open blocker, decisions ids; written by
   `lane_start`, `lane_relay` (on every state change it already saves), `lane_close`; read by `lane up --continue` and by the shepherd's
   model switch so that the FIRST line sent to a rebuilt/switched pane is a context handoff («Ты продолжаешь полосу X, task T, attempt N,
   последний вердикт …, открытый блокер …, читай .agent/artifacts/T/…»). Tests: record survives relay restart (write, kill, reload);
   a pane rebuilt by hand and re-registered via `lane rebind` receives the handoff line; a model switch receives it; mutation pairs.
3. **Preserve failed launches** (the branch's second idea): when `lane up` deletes a lane because the pane did not prove the model, the
   brief, task id and the reason must survive in `state/failed_launches.jsonl` (one line) and `lane up` of the same name must offer
   `--continue`-style reuse of the task id (no new id), so a second attempt does not lose the first's artifacts. Test with a fake orca.
4. **Docs + manifest.** `docs/JEV_SYSTEM_ONE.md` one section «Долговечное состояние полосы» (what is persisted, where, who reads it);
   `orchestration/docs/TASK_STATE.md` ported/updated to describe main's real form; `manifest.yaml` sha/version for changed hooked files.
   In RESULT: per branch commit — «ported / already on main (file:line) / dropped (why)»; the coordinator deletes both branches on merge.

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/lane_start.py`, `orchestration/lane_relay.py`, `orchestration/lane_close.py`, `orchestration/lane.py`, `orchestration/lane_shepherd.py` (handoff line only), `orchestration/lane_state.py`, new `orchestration/task_state.py` (only if the map needs it), tests, `orchestration/docs/*.md` named above, `docs/JEV_SYSTEM_ONE.md`, `manifest.yaml` |
| **Forbidden** | everything else; `~/.config/hollywool-agents/home/*`; TruthSource; ssh/prod; opening any live Orca panel; `lane gc --apply`; any `--keyed` or real Jev call |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider` | ALL GREEN, count = baseline on main (measure first; if main is red on the 11 relay tests «ПРИНЯТО без замера», merge `origin/main` again after lane `agents-tests-no-paid-sieve` lands — the coordinator will tell your reviewer) + yours |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks install` | «N pre-existing, 0 new» — measure N first |
| G3 | `python3 -m pytest orchestration/tests/test_lane_relay.py orchestration/tests/test_lane_start.py orchestration/tests/test_lane_shepherd.py -q` | green |
| G4 | mutation: drop the handoff line send → its test red; corrupt STATE record → reload test red; restore → green | outputs recorded |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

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
> Commit on the lane branch after each objective and `git push -u origin <branch>` (the push command ALONE on its line) are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## Blockers go to the reviewer, at once
A decision you cannot make → write `.agent/artifacts/<task-id>/BLOCKED.md` AND run `python3 orchestration/lane.py blocker --repo <repo-root> --lane agents-jev-durable-port "<one line>"` from the lane worktree. Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
Write `.agent/artifacts/<task-id>/ALIVE` with the UTC time, then `GATES_agents-jev-durable-port.md` (the table above with baseline numbers filled in), then start objective 1.
