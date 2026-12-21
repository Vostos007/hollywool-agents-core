# BRIEF agents-brief-template-and-dynamic-models

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` — the task id is in your НАРЯД.md (`Файлы задачи <task_…>`); use THAT directory for ALIVE, GATES, LEDGER, RESULT. · MEDIUM lane (4 objectives, ≤ 2 h each). Load `ponytail` (lite). Python + one YAML + one Markdown.

## Why (owner, 2026-09-21 20:20)
«Шаблон брифа с `<task-id>`; модели выбираются динамически, никакого хардкода — Jev выбирает из доступных.»
Two live defects today: (1) the coordinator's brief template told workers to write artifacts to `.agent/artifacts/<lane-name>/`, while НАРЯД.md, `lane_relay.find_result` and `lane_close.lane_results` look at `.agent/artifacts/<task-id>/` — a submission stayed invisible to the relay for 12 minutes (`orchestration/docs/LANE_BRIEF_TEMPLATE.md:70` says `<полоса>`, `:117` says `<слаг-задачи>`). (2) Model choice is hard-coded in code: `lane.py` falls back to `"terra"`, `lane_start.py` defaults the reviewer to `"grok"` in five places (~`:1264, :2219, :2262, :2308, :2313`; `lane.py:519`), `LAUNCH["grok"]` carries the model version literal `grok-4.7` as proof (`lane_start.py:406`), the `LAUNCH` table itself lives in Python. Jev (`orchestration/jev/dispatch.py::admit`, `--worker auto`) already knows how to choose; it must choose BOTH roles from what is actually available, and the menu must be data (`roster.yaml`), not code.

## Objective
_Commit after each._
1. **One artifacts path everywhere: `<task-id>`.** `orchestration/docs/LANE_BRIEF_TEMPLATE.md`: every mention of the artifacts directory becomes `.agent/artifacts/<task-id>/` with one sentence «id задачи — в НАРЯД.md»; add a short «Каталог артефактов» section stating that RESULT.md is read ONLY from there by relay and close. `lane_start.py` НАРЯД text (~`:1559, :1600`): print the ABSOLUTE task artifacts path once. Test (new file `orchestration/tests/test_brief_template_and_dynamic_models.py`): the template contains no `artifacts/<полоса>` / `<слаг-задачи>` / `<lane>`; the НАРЯД text contains the absolute task path; `find_result(lane, task)` and `lane_close.lane_results` resolve the same file for the same entry.
2. **Menu in data: `LAUNCH` moves to `roster.yaml`.** Each roster model gets `launch:` (command), `proof:` (what the status line shows — a regex or prefix, NOT a version literal: for grok `Grok \S+ \(` style, model version comes from `~/.grok/config.toml models.default`), `effort_flag:` (template or null). `lane_start.LAUNCH` becomes a view loaded from the roster (keep the name and tuple shape so existing tests and `worker_lane_contract` allowlist keep working); a roster model without `launch:` is «запуск не описан» (today's warning stays). No model id, version or command string remains as a literal in `lane_start.py`, `lane.py`, `lane_shepherd.py`, `lane_relay.py`, `jev/dispatch.py` — test: grep-free assertion via a small AST/regex scan over those files for `grok-4`, `gpt-5`, `glm-5`, `"terra"`, `"grok"` as defaults (the scan is the test; record its output). `hooks/worker_lane_contract.py` reads the same roster for its allowlist (it may already; verify, do not duplicate).
3. **Jev chooses both roles from the AVAILABLE set.** `jev/dispatch.py`: `available(home, role, now)` — roster models with `can: [role]`, launch CLI on PATH, no live `worker_limits.json` limit (via `temp_records`), provider not marked dead by the shepherd (`state/` dead-provider record if it exists; else say so). `lane up`: `--worker` default `auto`, `--reviewer` default `auto`; `auto` → `admit` picks worker from `available(worker)` by roster cost/preference order (cheap/free first; `default_worker` may stay as a preference weight, never as a fallback), reviewer from `available(reviewer)` excluding the worker's family (independence rule already in admit); nothing available → refuse with the list of why each candidate is out (no silent fallback to terra or grok). Remove every `or "grok"` / `or "terra"` default in `lane_start.py`, `lane.py`, `lane_relay.py` — the registry must carry the chosen ids. Tests: glm limited → next cheap worker; grok CLI missing → agy chosen; nothing → refusal text lists every candidate with its reason; explicit `--worker X` still refuses when X is unavailable (no substitution).
4. **Shepherd and relay read the same menu.** `lane_shepherd.py` model chain = `available(worker)` order at the moment of the switch (B3 already reads roster; make it use `available` so a limited/dead model is skipped); `lane_send`/`lane_start` idle recognizers take the model version from the roster `proof:` regex, not from literals. Regression from today: status line «Grok 4.7 (low) · always-approve» AND «Grok 4.6 (low) · always-approve» are both recognised as grok. Update `manifest.yaml` sha lines for every changed file (authorized).

## Boundaries
| | |
|---|---|
| **Your files** | `roster.yaml` (+ copy to `~/.config/hollywool-agents/home/roster.yaml` in RESULT instructions, do not touch the home copy yourself), `orchestration/docs/LANE_BRIEF_TEMPLATE.md`, `orchestration/lane_start.py` (LAUNCH view, proof, reviewer/worker defaults, НАРЯД path text), `orchestration/lane.py` (`up` defaults, `or "grok"`), `orchestration/lane_relay.py` (defaults only), `orchestration/lane_shepherd.py` (chain source only), `orchestration/lane_send.py` (recognizer source only), `orchestration/jev/dispatch.py`, `hooks/worker_lane_contract.py` (allowlist source only), `manifest.yaml`, tests: `test_lane_start.py` (only where a literal proof/default is asserted — one LEDGER line per changed assert), `test_lane.py`, `test_jev_dispatch.py`, `test_lane_shepherd.py`, `test_lane_send.py`, new `test_brief_template_and_dynamic_models.py` |
| **Forbidden** | `lane_close.py`, `lane_tabs.py`, `lane_own.py`, `terminal_gc.py`, `acceptance_check.py`, `lane_scope.sh`, briefs under `orchestration/briefs/` (including this one), TruthSource, `~/.grok/*`, ssh/prod, opening any live Orca panel, `lane gc --apply` |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests -q -p no:cacheprovider` | ALL GREEN, count = baseline on main prev-rev (measure first) + yours (state both) |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks` | «N pre-existing on main prev-rev, 0 new» — measure N first |
| G3 | `python3 -m pytest orchestration/tests/test_hooks_contract.py -q` | green (manifest sha lines match) |
| G4 | literal scan from objective 2 | zero model/version literals in the five files; output recorded |
| G5 | mutation pairs: (a) put `or "grok"` back → test red; (b) drop `launch:` from one roster model → «запуск не описан» test; restore → green | outputs recorded |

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
A decision you cannot make → write `.agent/artifacts/<task-id>/BLOCKED.md` AND run `python3 orchestration/lane.py blocker --repo <repo-root> --lane agents-brief-template-and-dynamic-models "<one line>"` from the lane worktree (if it refuses, say why in BLOCKED.md and use `ALLOW_DIRECT_ORCA_TERMINAL=1 orca-ide terminal send --terminal <reviewer_handle from НАРЯД> --enter --text "BLOCKED agents-brief-template-and-dynamic-models: <one line>"`). Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
`mkdir -p .agent/artifacts/<task-id> && date -Is > .agent/artifacts/<task-id>/ALIVE && echo "<agent name>" >> .agent/artifacts/<task-id>/ALIVE` (substitute the task id from НАРЯД.md).

## Gates ledger
Before coding, write `.agent/artifacts/<task-id>/GATES_agents-brief-template-and-dynamic-models.md`: one checkbox per Objective item and per gate row, each with the exact command and its expected output. Run every gate WHOLE. For every new rule add a mutation pair (break → red, restore → green) and record both outputs in `.agent/artifacts/<task-id>/LEDGER.md`. The root `GATES.md` is off limits.

## Result
`.agent/artifacts/<task-id>/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md`: `## Acceptance attempt 1`,
`Outcome`, `Reproduce`, a `### Brief evidence` table with one row per Objective number, `### Changed files`, and a line
`- Brief: <repo-root>/orchestration/briefs/BRIEF_agents-brief-template-and-dynamic-models.md`
(exactly that single absolute path, nothing else on the line). Last line: `СТОИМОСТЬ: время <hh:mm>, заходов <N>, токены <n/a or footer>`.
Then signal DONE (`python3 scripts/lane_send.py` is wired by the lane; if absent, write `DONE` as the last line of RESULT.md).
