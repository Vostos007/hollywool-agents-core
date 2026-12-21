# BRIEF agents-lane-close-brief-fingerprint

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/agents-lane-close-brief-fingerprint/` · SMALL lane (≤ 2 h). Load `ponytail` (lite). Python only.
Do NOT edit this brief's source after reading it; do not copy it anywhere.

## Why (coordinator, 2026-09-21 19:05, live incident)
Two honest, merged lanes (`agents-lanes-A-panel-ownership`, `agents-lanes-B-reviewer-chain`) could not be closed: `lane close` said «наряд подменён: BRIEF_….md не совпал с отпечатком реестра» for both, with clean trees and merged work; there is no override flag, so the coordinator closed four panels by hand.
Root cause (read `orchestration/lane_start.py` ~`:2244–2250` and `orchestration/lane_close.py::brief_matches_registry` ~`:125–175`): since `prev-rev` the registry `brief_sha` is the sha256 of the TASK COPY `НАРЯД.md` (which `#81` extends with a «Дерево полосы» header), but `lane close` hashes the file named on the RESULT `- Brief:` line — the coordinator's SOURCE brief. Copy ≠ source by design, so every honest close with an absolute `- Brief:` source path fails. A source edited after `lane up` (today: one `--text` fix, commit `prev-rev`) fails the same way, although the copy given to the worker never changed. The check must protect against a SUBSTITUTED brief, not against the coordinator fixing a typo in the source.

## Objective
_Commit after each._
1. **Fingerprint the copy the worker actually received.** In `lane_close.brief_matches_registry`: when RESULT's `- Brief:` names the registered source brief (`entry["brief"]`, compare resolved absolute paths), hash the task copy `<artifacts>/<entry["task"]>/НАРЯД.md` (find how `lane_start` derives `artifacts`; reuse, do not duplicate) and compare THAT with `entry["brief_sha"]`. If RESULT names any other file → keep today's refusal («наряд подменён»). If the task copy is missing → refuse with «копия наряда задачи не найдена: <path>» (never fall back to the source). Return text must name which file was hashed.
2. **Source drift is a note, not a refusal.** If the source brief's current sha differs from the sha the source had at `lane up`, print one line «исходник наряда изменён после подъёма: <source sha8> → <now sha8> (копия исполнителя не менялась)» and still accept. To make that possible, `lane_start.register(...)` stores `brief_source_sha` (sha256 of the source at lane up) next to `brief_sha`; entries without it are treated as «источник не записан» (accept, say so). Touch ONLY the `register` call site and the registry schema helpers — not pane creation.
3. **`lane up --continue` fingerprints the same way** (`orchestration/lane.py` ~`:508`): hash the new task copy `НАРЯД.md` (after it is written), not the source; store `brief_source_sha` too. Tests in your new file.
4. **Regression fixture from today.** Build a test from the live shape: registry entry `{brief: <abs source>, brief_sha: sha(copy with header), task: <id>}`, RESULT with `- Brief: <abs source>`, copy with the «Дерево полосы» header → accept; same with a swapped brief file → refuse; missing copy → refuse; source edited after up → accept with the drift note. Mutation pair: revert objective 1 → the honest case red.

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/lane_close.py` (only `brief_matches_registry` and its helpers), `orchestration/lane_start.py` (only the `register(...)` call and `register` signature/fields), `orchestration/lane.py` (only the `--continue` fingerprint block), `manifest.yaml` (sha256 lines + version bump for files you changed — authorized), tests: `orchestration/tests/test_lane_close.py`, `orchestration/tests/test_lane_close_cwd.py`, and a NEW `orchestration/tests/test_lane_close_brief_fingerprint.py` |
| **Forbidden** | everything else in `orchestration/`, `hooks/`, `jev/`, `acceptance_check.py`, shared tests `test_lane.py`, `test_lane_start.py` (read only; new tests go to your new file), TruthSource, ssh/prod, opening any live Orca panel, `lane gc --apply`, editing any brief under `orchestration/briefs/` |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests -q -p no:cacheprovider` | ALL GREEN, count = baseline on main prev-rev (measure before your first edit) + yours (state both) |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks` | «N pre-existing on main prev-rev, 0 new» — measure N first |
| G3 | `python3 -m pytest orchestration/tests/test_hooks_contract.py -q` | green (manifest sha lines match) |
| G4 | mutation pair for objective 1 and objective 2 (break → red, restore → green) | both outputs recorded |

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
A decision you cannot make → write `.agent/artifacts/agents-lane-close-brief-fingerprint/BLOCKED.md` AND run `python3 orchestration/lane.py blocker --repo <repo-root> --lane agents-lane-close-brief-fingerprint "<one line>"` from the lane worktree (B1 command; if it refuses, say why in BLOCKED.md and use `ALLOW_DIRECT_ORCA_TERMINAL=1 orca-ide terminal send --terminal <reviewer_handle from НАРЯД> --enter --text "BLOCKED agents-lane-close-brief-fingerprint: <one line>"`). Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
`mkdir -p .agent/artifacts/agents-lane-close-brief-fingerprint && date -Is > .agent/artifacts/agents-lane-close-brief-fingerprint/ALIVE && echo "<agent name>" >> .agent/artifacts/agents-lane-close-brief-fingerprint/ALIVE`

## Gates ledger
Before coding, write `.agent/artifacts/agents-lane-close-brief-fingerprint/GATES_agents-lane-close-brief-fingerprint.md`: one checkbox per Objective item and per gate row, each with the exact command and its expected output. Run every gate WHOLE. For every new rule add a mutation pair (break → red, restore → green) and record both outputs in `.agent/artifacts/agents-lane-close-brief-fingerprint/LEDGER.md`. The root `GATES.md` is off limits.

## Result
`.agent/artifacts/agents-lane-close-brief-fingerprint/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md`: `## Acceptance attempt 1`,
`Outcome`, `Reproduce`, a `### Brief evidence` table with one row per Objective number, `### Changed files`, and a line
`- Brief: <repo-root>/orchestration/briefs/BRIEF_agents-lane-close-brief-fingerprint.md`
(exactly that single absolute path, nothing else on the line). Last line: `СТОИМОСТЬ: время <hh:mm>, заходов <N>, токены <n/a or footer>`.
Then signal DONE (`python3 scripts/lane_send.py` is wired by the lane; if absent, write `DONE` as the last line of RESULT.md).
