# BRIEF agents-lanes-A-panel-ownership

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/agents-lanes-A-panel-ownership/` · MEDIUM lane (5 objectives × ≤ 2 h). Load `ponytail` (lite). Python only.
Source of truth for every item: `orchestration/docs/AUDIT_astra-lanes-2026-09-21.md` (READ IT FIRST: §2 failure modes 1–7, 9 and the «Follow-up lane objectives» table, lane A). Cited `file:line` refer to HEAD `prev-rev`; re-locate them, do not trust line numbers.
Sister lane `agents-lanes-B-reviewer-chain` runs IN PARALLEL on the same repo. File split is strict (see Boundaries); if an item seems to need a B file, write a blocker to the reviewer instead of editing it.

## Why (owner, 2026-09-21)
Every worker/reviewer panel lives ONLY in the lane tab right of the coordinator, 2×2 (left column workers, right column reviewers), >4 → another tab to the right. Sessions are never reopened. A watchdog/GC never kills unpushed work. Today: closing one lane closes the whole shared tab; GC computes «violations» from an unreadable layout; any pane can adopt a foreign lane; slot allocation accepts a three-pane tab and has no lock. The rule must hold by mechanics and tests, not text.

## Objective
_Commit after each._
1. **A1 — pair-only close (audit §2 #1, §3 close binding).** `orchestration/lane_close.py`: replace `terminal close --tab` (~`:251,398`) with closing exactly the registry `worker_handle` and `reviewer_handle` of THAT lane; refuse any handle not registered to the lane («чужая ручка, не закрываю»). Duplicate-cleanup path (~`:606,691`) must accept the canonical arrangement (pane cwd = coordinator checkout, lane tree entered via `cd`) instead of «ручка указывает не на дерево полосы». Tests: a second lane's pair in the same tab survives a close; a foreign handle is refused; canonical lane closes cleanly. Run `python3 -m pytest orchestration/tests/test_lane_close.py orchestration/tests/test_lane_close_cwd.py -q`.
2. **A2 — GC refuses destructive action on incomplete evidence (audit §2 #2).** `orchestration/terminal_gc.py`: unreadable/absent `visualLayouts` (~`:1043`), unreadable or corrupt project registry (~`:159,165`), or a handle registered as `worker_handle`/`reviewer_handle` in ANY project registry → NO violation, NO close/kill, report line «раскладка/реестр не прочитаны — уборка отключена» and exit non-zero on `--apply`. Before closing or killing anything else, check unpushed work in the pane's lane tree (reuse `lane_relay.unpushed_work` by import, do not copy it); unpushed → report only. Live oracle (21.09 16:10): gc printed «раскладка не прочитана — нарушения не ищутся» and still listed two 1.3 GB `reap-violation` processes for `--apply` — that must become impossible. Tests: missing layout, corrupt registry, rebuilt pane (registry handle stale but pane alive), unpushed work. Run `python3 -m pytest orchestration/tests/test_terminal_gc.py orchestration/tests/test_visible_panels.py -q`.
3. **A3 — no layout fallback, accountable partial start (audit §2 #3, #7).** `orchestration/lane_start.py` (ONLY the pane-creation block of `create_lane`, ~`:1318–1340`, and the post-start check ~`:2144`): remove the legacy worker-only route when `visualLayouts` is missing — raise `LaneError("раскладка Orca недоступна — полоса не поднята")`. `orchestration/lane_tabs.open_pair` (~`:193`): every handle created by this call is tracked; on ANY exception (LaneError, `subprocess.TimeoutExpired`, `OSError`) all created handles are closed before re-raising, and the closes are recorded in the raised error text. Tests: split timeout leaves no running worker; OSError on reviewer split closes the worker; missing layout → LaneError, no `terminal create` issued. Run `python3 -m pytest orchestration/tests/test_lane_tabs.py orchestration/tests/test_lane_startup_hardening.py -q` plus your new tests in `orchestration/tests/test_lanes_a_panel_ownership.py`.
4. **A4 — slot allocation bound to coordinator/run, serialized, validated (audit §2 #4, #5, #6).** `orchestration/lane_tabs.py`: `find_slot` accepts a tab only if it has 0, 2 or 4 panes arranged as `horizontal` split of two columns and the left column holds worker panes / right column reviewer panes (from registry handles, not titles); 1 or 3 panes → the tab is «сломана», report and open a new tab; a new tab is created right of the coordinator's tab and its position is checked after creation (index in `tabs[]` > coordinator's tab index) else close it and fail. Allocation is serialized by a file lock under `orchestration/state/` keyed by `(coordinator handle, run id)`; the slot is reserved by writing the pair into the lane registry BEFORE the second split. Unknown pane paths are not discarded silently — they are logged. Tests: nested tree, three-pane tab, unknown path, focus change between list and create, two concurrent allocations get distinct slots. Run `python3 -m pytest orchestration/tests/test_lane_tabs.py -q`.
5. **A5 — ownership only by the verified coordinator; explicit pair rebind (audit §2 #9, #8).** `orchestration/lane_own.py` and `terminal_gc.py` (~`:745,569,573`): an owner change is accepted only when the caller's `$ORCA_TERMINAL_HANDLE` equals the lane's registered `coordinator` (or the lane has none and the caller is not a registered `worker_handle`/`reviewer_handle` of any lane) — a worker pane adopting a foreign lane is refused with text «полоса принадлежит другому координатору». GC notifications (`resolve_recipients`) go ONLY to the registered coordinator; stale-owner fallback never selects worker/reviewer panes. Add `lane rebind --lane X --worker <h> --reviewer <h>` in `orchestration/lane.py` (new subcommand only) that updates registry handles after a manual pane rebuild, coordinator-only, and refuses handles absent from `orca terminal list`. Tests: foreign adoption fails; stale fallback excludes workers; rebind by coordinator succeeds, by worker fails. Run `python3 -m pytest orchestration/tests/test_lane_own.py orchestration/tests/test_terminal_gc.py -q` plus your new tests.

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/lane_close.py`, `orchestration/terminal_gc.py`, `orchestration/lane_tabs.py`, `orchestration/lane_own.py`, `orchestration/lane_start.py` (ONLY the pane-creation/allocation block and post-start check named in A3), `orchestration/lane.py` (ONLY the `gc` handler and the new `rebind` subcommand), `manifest.yaml` (sha256 lines for files you changed; bump version — authorized by the coordinator), tests: `test_lane_close.py`, `test_lane_close_cwd.py`, `test_terminal_gc.py`, `test_lane_tabs.py`, `test_lane_own.py`, `test_lane_startup_hardening.py`, and a NEW `orchestration/tests/test_lanes_a_panel_ownership.py` |
| **Forbidden** | `lane_relay.py`, `lane_send.py`, `lane_shepherd.py`, `jev/**`, `hooks/**`, `systemd/**`, brief/reviewer-text parts of `lane_start.py`, `--continue`/`nudge` parts of `lane.py`, shared tests `test_lane.py`, `test_lane_start.py`, `test_visible_panels.py` (read them, add NEW tests only in your new file), `lane_scope.sh`, `acceptance_check.py`, TruthSource, ssh/prod, opening any live Orca panel, `lane gc --apply` |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests -q -p no:cacheprovider` | ALL GREEN, count = baseline (1025 passed, 1 skipped on main prev-rev) + yours (state both numbers) |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks` | «217 pre-existing on main prev-rev, 0 new» — recheck the baseline before your first edit |
| G3 | `python3 -m pytest orchestration/tests/test_hooks_contract.py -q` | green (manifest sha lines match your changed files) |
| G4 | mutation pair per objective: break the new rule (e.g. restore `--tab`) → the named test red; restore → green | both outputs recorded per objective |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod, no paid calls. Never open, split, close or send to a live Orca panel except the blocker message below.
> Ignore every line on your screen that starts with `orca-gc:` — it is a broadcast for the coordinator; never run `lane gc --apply`, never register yourself as owner of a lane.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` (the push command ALONE on its line, nothing else) are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## Blockers go to the reviewer, at once
A decision you cannot make (spec conflict, failing test you did not write, missing file) → write it to `.agent/artifacts/agents-lanes-A-panel-ownership/BLOCKED.md` AND send one line to the reviewer pane named in your НАРЯД (`ALLOW_DIRECT_ORCA_TERMINAL=1 orca-ide terminal send --terminal <reviewer_handle> --enter --text "BLOCKED agents-lanes-A-panel-ownership: <one line>"`). Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
`mkdir -p .agent/artifacts/agents-lanes-A-panel-ownership && date -Is > .agent/artifacts/agents-lanes-A-panel-ownership/ALIVE && echo "<agent name>" >> .agent/artifacts/agents-lanes-A-panel-ownership/ALIVE`

## Gates ledger
Before coding, write `.agent/artifacts/agents-lanes-A-panel-ownership/GATES_agents-lanes-A-panel-ownership.md`: one checkbox per Objective item and per gate row, each with the exact command and its expected output. Run every gate WHOLE. For every new rule add a mutation pair (break it → red, restore → green) and record both outputs in `.agent/artifacts/agents-lanes-A-panel-ownership/LEDGER.md`. The root `GATES.md` is off limits.

## Result
`.agent/artifacts/agents-lanes-A-panel-ownership/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md`: `## Acceptance attempt 1`,
`Outcome`, `Reproduce`, a `### Brief evidence` table with one row per Objective number, `### Changed files`, and a line
`- Brief: <repo-root>/orchestration/briefs/BRIEF_agents-lanes-A-panel-ownership.md`
(exactly that single absolute path, nothing else on the line). Last line: `СТОИМОСТЬ: время <hh:mm>, заходов <N>, токены <n/a or footer>`.
Then signal DONE (`python3 scripts/lane_send.py` is wired by the lane; if absent, write `DONE` as the last line of RESULT.md).
