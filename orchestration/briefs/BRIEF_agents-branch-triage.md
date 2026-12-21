# BRIEF agents-branch-triage

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · MEDIUM lane (≤ 2 h). Load `ponytail` (lite). Python + git.

## Why (owner, 2026-09-21 23:05)
«Дерево надо почистить и всё слить, чтобы не было грязных веток и осталась одна main». Pass 1 is done by the coordinator:
every branch that was merged or content-equal to `origin/main` is deleted. What is left has UNIQUE commits and (mostly) conflicts with
`main` — see `orchestration/docs/BRANCH_TRIAGE_2026-09-21.md` (section `hollywool-agents`, 11 branches). Most of them are earlier
attempts at work that landed today in another form (visible panels A/B, gc semantics, temporary records, no-bypass hook, lane close).
Nothing is merged blindly: a branch is either proven superseded and deleted, or its still-missing piece is ported onto `main` as a small
commit with a test. The install test-suite is also red on `main` (9 tests in `install/tests/test_command_gates.py`,
`install/tests/test_projects_check.py`) — nobody runs it in the lane gate; that ends today.

## Objective
_Commit after each._
1. **Verdict per branch** in `orchestration/docs/BRANCH_TRIAGE_2026-09-21.md` (append a `## Verdicts` table): for each of the 11 branches —
   `SUPERSEDED by <main sha(s)>` with the proof (which main commit carries the same behaviour: name the function/test), or
   `PORT <what>` (the one still-missing piece, ≤ 1 h), or `OWNER` (a product decision you cannot make; one paragraph what it is and what
   it would change). `Vostos007/jev-durable-integration` and `feat/jev-durable-goals` (durable task state, WIP) are `OWNER` unless
   `orchestration/task_state.py` already exists on main. Read the branch diffs with `git diff origin/main...<branch>`; do not check
   them out over the lane worktree.
2. **Ports** for every `PORT` row: cherry-pick or re-implement on the lane branch, minimal, each with a test that fails without the port
   (record the mutation pair in LEDGER). Expected small ports, verify before assuming: `fix/lane-gc-separator` (`lane gc -- --apply`
   argv separator), `gate/lane-contract-sees-naryad` (contract sees НАРЯД.md), `fix/watcher-single-session-routing` (gc routes to one
   proven session), `feat/lane-stats` (`lane.py stats` CLI — port only if the acceptance-schema part is not already on main).
3. **Install suite green.** Fix the 9 red tests in `install/tests/` on `main` — first find WHY they went red (`git log -3 --
   install/ hooks/no_hidden_agents.py`), then fix the code or, if the assertion describes a behaviour the owner replaced on 21.09
   (canonical LAUNCH strings, `~/.agents/hooks` parity), flip the assertion with a LEDGER line citing the main commit that changed the
   rule. Add `install/tests` to the lane gate row in `orchestration/docs/LANE_BRIEF_TEMPLATE.md` (G1 becomes
   `python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider`).
4. **Cleanup list for the coordinator** in RESULT: exact `git branch -D` / `git push origin --delete` / `git worktree remove` lines for
   every `SUPERSEDED` and every ported branch (worktrees under `<workspaces>/hollywool-agents/`,
   `/tmp/opencode/lane-gc-separator`, `<repo-root>-lane-binding-20260921`). You do NOT delete branches or
   worktrees yourself. `manifest.yaml` sha/version for changed hooked files (authorized).

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/docs/BRANCH_TRIAGE_2026-09-21.md`, `orchestration/docs/LANE_BRIEF_TEMPLATE.md` (gate row only), files touched by an accepted PORT (name each in LEDGER before editing), `install/**`, `hooks/**` only where a red install test points, `manifest.yaml`, tests for the above |
| **Forbidden** | deleting any branch/worktree; `git merge` of any listed branch; `orchestration/jev/**` (another lane works there); `~/.config/hollywool-agents/home/*`; TruthSource; ssh/prod; opening any live Orca panel; `lane gc --apply` |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider` | ALL GREEN (baseline on main `prev-rev`: orchestration green, install 9 red — measure first) |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks install` | «N pre-existing, 0 new» — measure N first |
| G3 | `python3 -m pytest orchestration/tests/test_hooks_contract.py -q` | green |
| G4 | one mutation pair per PORT (remove the port → its test red; restore → green) | outputs recorded |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit (objective 3 names the single exception and requires the citing LEDGER line).
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod, no paid calls. Never open, split, close or send to a live Orca panel except the blocker command below.
> Ignore every line on your screen that starts with `orca-gc:` — it is a broadcast for the coordinator; never run `lane gc --apply`, never register yourself as owner of a lane.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` (the push command ALONE on its line) are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## Blockers go to the reviewer, at once
A decision you cannot make → write `.agent/artifacts/<task-id>/BLOCKED.md` AND run `python3 orchestration/lane.py blocker --repo <repo-root> --lane agents-branch-triage "<one line>"` from the lane worktree. Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
`mkdir -p .agent/artifacts/<task-id> && date -Is > .agent/artifacts/<task-id>/ALIVE && echo "<agent name>" >> .agent/artifacts/<task-id>/ALIVE`

## Gates ledger
Before coding, write `.agent/artifacts/<task-id>/GATES_agents-branch-triage.md`: one checkbox per Objective item and per gate row with the exact command and expected output. Run every gate WHOLE; mutation pair outputs go to `.agent/artifacts/<task-id>/LEDGER.md`. The root `GATES.md` is off limits.

## Result
`.agent/artifacts/<task-id>/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md`: `## Acceptance attempt 1`, `Outcome`, `Reproduce`, `### Brief evidence` (one row per Objective), `### Changed files`, the cleanup list of objective 4, and a line
`- Brief: <repo-root>/orchestration/briefs/BRIEF_agents-branch-triage.md`
(exactly that single absolute path). Last line: `СТОИМОСТЬ: время <hh:mm>, заходов <N>, токены <n/a or footer>`. Then signal DONE.
