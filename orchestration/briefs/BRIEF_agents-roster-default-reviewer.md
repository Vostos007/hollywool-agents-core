# BRIEF agents-roster-default-reviewer

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · SMALL lane (≤ 1 h). Load `ponytail` (lite). Python + YAML.

## Why (owner, 2026-09-21 21:40)
«grok 4.7 — проверяющий по умолчанию» AND «модели выбираются динамически, Jev выбирает из доступных». After `prev-rev` Jev orders reviewers by cost only: `available(home, "reviewer")` → `[glm-5.3, agy, sonnet, grok, pi, astra]`, so Jev may pick glm-5.3 as reviewer. The preference must be DATA in `roster.yaml`, mirroring `default_worker` (`orchestration/jev/dispatch.py::_preference_key` ~`:249`, `install/roster.py` ALLOWED ~`:83` and booleans ~`:107`).

## Objective
_Commit after each._
1. **`default_reviewer: true` in roster.** `install/roster.py`: allow the key (ALLOWED list and the boolean check, exactly like `default_worker`). `roster.yaml`: set `default_reviewer: true` on `grok` with a one-line note «владелец 21.09: grok 4.7 проверяющий по умолчанию; вес, не fallback». Validate with the repo's roster check (find it: `install/roster.py` CLI or the test that loads roster) and record the output.
2. **Role-aware preference.** `dispatch._preference_key(model, role)`: weight 0 when `model.get(f"default_{role}")` is true, else 1; then cost rank. Every caller passes the role (`available`, admission ordering, shepherd chain via `available(worker)`). A model with `default_reviewer` but unavailable is still excluded — the weight never becomes a fallback (test). Tests in a NEW `orchestration/tests/test_roster_default_reviewer.py`: (a) with the live-shaped roster fixture, `available(home, "reviewer")[0] == "grok"`; (b) grok limited in `worker_limits.json` → first is the next by cost and grok is in the excluded map with the reason; (c) `available(home, "worker")` order unchanged by the new key (glm-flash still first); (d) `install/roster.py` rejects a non-boolean `default_reviewer`.
3. **RESULT says how to apply:** the coordinator copies `roster.yaml` to `~/.config/hollywool-agents/home/roster.yaml` after merge (you do NOT touch the home copy). Update `manifest.yaml` sha lines for changed files (authorized).

## Boundaries
| | |
|---|---|
| **Your files** | `roster.yaml`, `install/roster.py`, `orchestration/jev/dispatch.py` (only `_preference_key` and its call sites), `manifest.yaml`, tests: `test_jev_dispatch.py` (only where the preference order is asserted — one LEDGER line per changed assert), new `test_roster_default_reviewer.py` |
| **Forbidden** | everything else; `~/.config/hollywool-agents/home/*`; briefs; TruthSource; ssh/prod; opening any live Orca panel; `lane gc --apply` |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests -q -p no:cacheprovider` | ALL GREEN, count = baseline on main prev-rev (measure first) + yours |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks install` | «N pre-existing, 0 new» — measure N first |
| G3 | `python3 -m pytest orchestration/tests/test_hooks_contract.py -q` | green |
| G4 | mutation: drop the `default_{role}` weight → test (a) red; restore → green | outputs recorded |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod, no paid calls. Never open, split, close or send to a live Orca panel except the blocker command below.
> Ignore every line on your screen that starts with `orca-gc:` — it is a broadcast for the coordinator; never run `lane gc --apply`, never register yourself as owner of a lane.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` (the push command ALONE on its line) are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## Blockers go to the reviewer, at once
A decision you cannot make → write `.agent/artifacts/<task-id>/BLOCKED.md` AND run `python3 orchestration/lane.py blocker --repo <repo-root> --lane agents-roster-default-reviewer "<one line>"` from the lane worktree. Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
`mkdir -p .agent/artifacts/<task-id> && date -Is > .agent/artifacts/<task-id>/ALIVE && echo "<agent name>" >> .agent/artifacts/<task-id>/ALIVE`

## Gates ledger
Before coding, write `.agent/artifacts/<task-id>/GATES_agents-roster-default-reviewer.md`: one checkbox per Objective item and per gate row with the exact command and expected output. Run every gate WHOLE; mutation pair outputs go to `.agent/artifacts/<task-id>/LEDGER.md`. The root `GATES.md` is off limits.

## Result
`.agent/artifacts/<task-id>/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md`: `## Acceptance attempt 1`, `Outcome`, `Reproduce`, `### Brief evidence` (one row per Objective), `### Changed files`, and a line
`- Brief: <repo-root>/orchestration/briefs/BRIEF_agents-roster-default-reviewer.md`
(exactly that single absolute path). Last line: `СТОИМОСТЬ: время <hh:mm>, заходов <N>, токены <n/a or footer>`. Then signal DONE.
