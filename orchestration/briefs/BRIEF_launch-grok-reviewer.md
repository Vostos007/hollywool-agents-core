# BRIEF launch-grok-reviewer

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/launch-grok-reviewer/`
Tests: `<home>/Dev/Hollywool-BITRIX/.venv/bin/python -m pytest orchestration/tests -q -p no:cacheprovider --ignore=orchestration/tests/test_acceptance_check.py --ignore=orchestration/tests/test_merge_controller.py`
(run it first and write the baseline numbers into LEDGER.md; a pre-existing failure is named, not touched).
Read `AGENTS.md`, `orchestration/docs/LANE_BRIEF_TEMPLATE.md`, `orchestration/docs/LANE_STARTUP_TRAPS.md` if present, `manifest.yaml` header
(every edited `own` file needs its sha256 updated there — `test_hooks_contract.py::test_manifest_sha_matches_repo_files` enforces it).

## Why (owner, 2026-09-18, verbatim)
«используй grok так же для проверок, он у нас до 22 сентября оплачен». `roster.yaml` knows `grok` (`can: [reviewer]`), but
`lane_start.LAUNCH` has no entry, so `lane_start … --reviewer grok` prints «реестр знает grok, LAUNCH — нет: запуск не описан» and
the relay cannot raise a grok panel after a worker's delivery. Coordinators fall back to agy by hand. Fix the tool, not the run.

## Facts
- `LAUNCH` in `orchestration/lane_start.py:~350`: `id → (panel command, model string the panel must show on screen, effort flag template
  or None)`. After the panel starts, `lane_start` asks a probe question and reads the screen; the proof is the model string (see the
  `pi` and `sonnet` comments there and the `.agent/artifacts/panel-proof/*.json` idle screens).
- grok CLI: `~/.local/bin/grok` (Grok Build, model grok-4.6). Known from 16.09: `grok -p '…' --always-approve --no-subagents --max-turns 1`
  answers without TUI; the interactive TUI is `grok` (flags `--always-approve`, `--cwd <dir>`). Verify the exact TUI flags with
  `grok --help` — run it ONLY inside a visible Orca panel (hook `no_hidden_agents` blocks hidden runs), e.g. `orca terminal create
  --command 'grok --help'`, and paste the relevant lines into LEDGER.md.
- Reviewer panels get the lane's `ПРОВЕРКА.md` via the relay (`lane_relay.py:~300`, `launch_client(LAUNCH[...])`).

## Objective
1. **Live proof first**: raise ONE visible grok panel in the lane worktree (`orca terminal create --worktree path:<lane tree> --command
   '<candidate command>'`), wait for `tui-idle`, read the screen, save it as `.agent/artifacts/panel-proof/grok-idle-screen.json` (same
   shape as `pi-idle-screen.json`) and write into LEDGER.md the exact header/status text that names the model (e.g. «grok-4.6»). Close the
   panel. If the screen never names the model, stop and write that — no guessing.
2. `LAUNCH["grok"] = ("<command from step 1, auto-approve on>", "<model string from the screen>", None)` plus a comment with the date and the
   proof file, in the same style as `pi`/`sonnet`. `roster.yaml` is NOT edited (the id already exists).
3. Tests in `orchestration/tests/test_lane_start.py`: `grok` is in `LAUNCH`, the roster/LAUNCH cross-check passes with it, the proof
   matcher recognises the saved idle screen (fixture = the JSON from step 1), and `panel_command("grok", effort="high")` emits no effort flag.
4. `lane_relay`: no code change expected; prove by test or by the existing tests that a `reviewer_model="grok"` is now accepted
   (`self.reviewer_model in LAUNCH`). If a change IS needed, keep it to that condition.
5. Doc: one paragraph in `orchestration/docs/LANE_STARTUP_TRAPS.md` (or `LANE_BRIEF_TEMPLATE.md` if the traps file is absent):
   «grok как проверяющий: `--reviewer grok`, оплачен до 22.09.2026, потом спросить владельца».

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/lane_start.py` (LAUNCH + comment only), `orchestration/lane_relay.py` (only item 4), `orchestration/tests/test_lane_start.py`, `orchestration/tests/test_lane_relay.py`, `.agent/artifacts/panel-proof/grok-idle-screen.json`, the doc paragraph, `manifest.yaml` (sha lines only) |
| **Forbidden** | `roster.yaml`, `hooks/**`, `install/**`, other LAUNCH entries, root `GATES.md`; no headless agent runs (`ALLOW_HEADLESS_AGENT` is not yours to set) |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | the pytest command above | baseline + your tests, no new failures |
| G2 | mutation pair: remove `grok` from LAUNCH → your cross-check test red; restore → green | recorded both ways |
| G3 | `python3 orchestration/lane.py up --name probe-grok --brief orchestration/briefs/BRIEF_launch-grok-reviewer.md --worker glm-flash --reviewer grok --dry-run --repo <home>/Dev/Hollywool-BITRIX` | no line «LAUNCH — нет» for grok |

## Navigation ladder
`ripwire . --for="<english question>"` → `codegraph callers|impact <symbol>` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod, no paid calls beyond the ONE grok probe panel.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch and `git push -u origin <branch>` are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (gitignored) — EXCEPT `.agent/artifacts/panel-proof/grok-idle-screen.json` if that directory is tracked in this repo (check `git ls-files .agent/artifacts/panel-proof`); otherwise copy the fixture into `orchestration/tests/fixtures/` and reference it from the test.

## First action: ALIVE
`mkdir -p .agent/artifacts/launch-grok-reviewer && date -Is > .agent/artifacts/launch-grok-reviewer/ALIVE && echo "<agent name>" >> .agent/artifacts/launch-grok-reviewer/ALIVE`

## Gates ledger
Before coding, write `.agent/artifacts/launch-grok-reviewer/GATES_launch-grok-reviewer.md`: one checkbox per Objective item and per gate row,
each with the exact command and expected output. Run every gate WHOLE; record mutation pairs in `.agent/artifacts/launch-grok-reviewer/LEDGER.md`.

## Result
`.agent/artifacts/launch-grok-reviewer/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md`: `## Acceptance attempt 1`, `Outcome`,
`Reproduce`, `### Brief evidence` (one row per Objective), `### Changed files`, and the line
`- Brief: <repo-root>/orchestration/briefs/BRIEF_launch-grok-reviewer.md` (exactly that path, nothing else on the line).
Last line: `СТОИМОСТЬ: время <hh:mm>, заходов <N>, токены <n/a or footer>`. Then signal DONE (`python3 scripts/lane_send.py` if wired, else `DONE` as the last line).
