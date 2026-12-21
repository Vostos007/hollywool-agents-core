# BRIEF agents-lane-tab-canon

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/agents-lane-tab-canon/` · SMALL lane (≤ 2 h). Load `ponytail` (lite). Python only.

## Why (owner, 2026-09-21 09:20, verbatim rule)
«Каждую модель запускать через + справа от своей вкладки в Orca — новая вкладка, сплит до 4 терминалов (1 и 2 — воркеры, 3 и 4 — проверяющие; они
взаимодействуют друг с другом, координатор не вмешивается). Больше — ещё одна вкладка правее. НИКУДА больше НИКОГДА. Не переоткрывать окна: если тема
продолжается, текущие сессии продолжают работать. Лимит модели — сменить модель в той же панели, не перезапускать.»
Night 20→21.09: `lane_start.py::create_lane` opened every worker with `orca terminal create --worktree path:<lane tree>` → Orca answered
`could not make it discoverable` (background handle); three lanes stood idle 11–13 h unseen. `lane_relay.py` opens a NEW grok panel per RESULT.
Canon and split geometry: coordinator memory `feedback-orca-tab-canon` (copied below). Workers default: `terra` (LAUNCH id), reviewers: `grok`/`agy`.

Split geometry (verified 21.09 live, tab c0ae5545): `orca terminal create --worktree active --focus --title "Полосы <A>+<B> · …" --command <worker A>`
→ `split --terminal <A> --direction horizontal --command <reviewer A>` (RIGHT) → `split --terminal <A> --direction vertical --command <worker B>` (BELOW A)
→ `split --terminal <reviewer A> --direction vertical --command <reviewer B>`. `horizontal` = left/right, `vertical` = up/down. Verify with
`orca terminal list --include-visual-layouts --json`: every handle must appear inside `visualLayouts[].root.tabs[].panes`. Panel command must start with
`LANE_NAME=<lane> <repo-root>/orchestration/lane_scope.sh …` (hook `worker_lane_contract.py`); the lane tree is entered via
`lane_scope.sh sh -c 'cd <tree> && exec <agent>'` because the tab must live in the coordinator's checkout (`--worktree active`), not in the lane tree.
`split` response handle is at `result.split.handle`.

## Objective
_Commit after each._
1. `orchestration/lane_tabs.py` (new, ≤ 200 lines): `find_slot(orca) -> Slot | None` reads `terminal list --include-visual-layouts --json`, finds a tab whose
   title starts with `Полосы` and has < 4 panes, returns `(tab_id, worker_anchor_handle, reviewer_anchor_handle, position)`; none → `None` (caller creates a tab).
   `open_pair(orca, lane, worker_cmd, reviewer_cmd, slot) -> (worker_handle, reviewer_handle, tab_id)` does the create/split sequence above (first pair =
   create + split right; second pair = split below A + split below reviewer A) and re-reads the layout to assert both handles are attached; a detached
   handle → `LaneError("панель создана, но не в раскладке: <handle>")` after closing it.
2. `lane_start.py::create_lane`: replace the `orca terminal create --worktree path:<lane_dir>` call with `lane_tabs.open_pair(...)`; the worker command is
   `scoped(name, f"sh -c 'cd {lane_dir} && exec {command}'")`; the reviewer panel is opened AT LANE START with the reviewer's launch command from `LAUNCH`
   (idle until delivery). Registry entry gains `worker_handle`, `reviewer_handle`, `tab_id`. `panel_proof`/`wait_for_*_panel` keep working on `worker_handle`.
3. `lane_relay.py`: on RESULT do NOT create a panel — send the reviewer brief into the lane's `reviewer_handle` (`orca terminal send --enter`); on VERDICT
   ВОЗВРАТ the relay sends nothing to the worker (the reviewer does, per its brief) — relay only re-pings the reviewer if no VERDICT within 10 min of RESULT.
   `reviewer_brief` text gains two lines: «замечания отправляй воркеру сам: orca terminal send --terminal <worker_handle> --enter» and «координатору — только ПРИНЯТО/ВОЗВРАТ».
4. `lane.py up --continue <lane>`: same worktree, same `worker_handle`/`reviewer_handle` from the registry, new brief file → send «new brief: <path>» into the
   worker panel; refuse if either handle is gone (then a normal `up` is required). No new panels.
5. `roster.yaml`: `terra` gets `default_worker: true`; `lane up` without `--worker` picks it. The paid deepseek entry stays as fallback with the note «only when
   terra is unavailable» (owner 21.09). No OpenRouter model anywhere.
6. Tests `orchestration/tests/test_lane_tabs.py` with a fake `orca` (recorded JSON: empty layout; one tab with 2 panes; one tab with 4 panes; a handle present
   in `terminals` but absent from `visualLayouts`): (a) first lane → create + 1 split (catches «worker created in lane tree / background»); (b) second lane →
   2 splits into the same tab, third lane → new tab (catches «panels stacked into one tab»); (c) detached handle → LaneError and `terminal close` called
   (catches «visible one, working four»); (d) relay on RESULT → `terminal send` to `reviewer_handle`, zero `terminal create` (catches «new grok panel per delivery»);
   (e) `--continue` with a dead handle → refusal text. Each test states the bug it catches.

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/lane_tabs.py` (new), `orchestration/lane_start.py` (panel block in `create_lane` + registry fields), `orchestration/lane_relay.py` (reviewer raise + brief text), `orchestration/lane.py` (`--continue`), `roster.yaml` (default worker note), tests |
| **Forbidden** | `jev/**`, `acceptance_check.py`, `lane_scope.sh`, hooks in `hooks/**`, `manifest.yaml` sha lines, ssh/prod, opening any live panel outside tests |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests -q -p no:cacheprovider` | ALL GREEN, count = current + yours (state both) |
| G2 | `ruff check orchestration` | clean (or pre-existing findings unchanged by you) |
| G3 | `python3 orchestration/lane.py up --dry-run --name probe --brief orchestration/briefs/BRIEF_agents-lane-tab-canon.md --worker terra --reviewer grok` | brief accepted, no panel opened |
| G4 | mutation pair: make `find_slot` ignore the 4-pane limit → test (b) red; restore → green | both outputs recorded |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod, no paid calls. Never open a live Orca panel — tests use the fake `orca` only.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## First action: ALIVE
`mkdir -p .agent/artifacts/agents-lane-tab-canon && date -Is > .agent/artifacts/agents-lane-tab-canon/ALIVE && echo "<agent name>" >> .agent/artifacts/agents-lane-tab-canon/ALIVE`

## Gates ledger
Before coding, write `.agent/artifacts/agents-lane-tab-canon/GATES_agents-lane-tab-canon.md`: one checkbox per Objective item and per gate row, each with the exact
command and its expected output. Run every gate WHOLE. For every new rule add a mutation pair (break it → red, restore → green) and
record both outputs in `.agent/artifacts/agents-lane-tab-canon/LEDGER.md`. The root `GATES.md` is off limits.

## Result
`.agent/artifacts/agents-lane-tab-canon/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md`: `## Acceptance attempt 1`,
`Outcome`, `Reproduce`, a `### Brief evidence` table with one row per Objective number, `### Changed files`, and a line
`- Brief: <repo-root>/orchestration/briefs/BRIEF_agents-lane-tab-canon.md`
(exactly that single absolute path, nothing else on the line). Last line: `СТОИМОСТЬ: время <hh:mm>, заходов <N>, токены <n/a or footer>`.
Then signal DONE to the coordinator (`python3 scripts/lane_send.py` is wired by the lane; if absent, write `DONE` as the last line of RESULT.md).
