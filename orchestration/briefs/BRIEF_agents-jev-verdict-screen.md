# BRIEF agents-jev-verdict-screen

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · SMALL lane (≤ 1.5 h). Load `ponytail` (lite). Python.

## Why (owner, 2026-09-21 23:40, launch after the morning report of 22.09)
Today Jev screens the WORKER's diff before the reviewer (`lane_relay.jev_screen`, `orchestration/jev/diff_screen.py`); nobody screens the
REVIEWER's verdict. Three false «ПРИНЯТО» in one night (30.08) is the incident this closes: a verdict that accepts without its OWN measurement
(no test counts, no command, no HEAD it ran against) must not reach the coordinator as an acceptance. Jev decides only «is this verdict an
empty paper?»; correctness of code stays with tests + mutation + the reviewer. Pattern: `orchestration/jev/night.py` (one state → noul,
fail-closed, `--keyed`), and `jev_screen` for the relay hook-up.

## Objective
_Commit after each._
1. **Question kind `VERDICT_EVIDENCE` in `rules.py`** (append only): `VERDICT_EVIDENCE` dict (EN instructions/true_when/false_when),
   `VERDICT_EVIDENCE_THRESHOLD = 0.7`, `verdict_evidence_question()`. State = the verdict text. true_when: the verdict states an acceptance
   («ПРИНЯТО») AND contains the reviewer's own measurement — at least one command it ran with its numeric outcome (passed/failed counts,
   rc, ruff totals), the HEAD sha it measured, and a distinct measurement section (not only quotes of the worker's LEDGER/RESULT).
   false_when: the verdict is a return («ВОЗВРАТ») or an acceptance whose numbers are absent or only repeat the worker's report.
   Same docstring rule as every question: measured fixture (objective 3).
2. **Adapter `orchestration/jev/verdict_screen.py`** — `screen_verdict(text) -> Verdict(noul, evidenced: bool, degraded: bool)` and
   CLI `python3 -m orchestration.jev.verdict_screen <VERDICT.md> [--json] [--backend] [--keyed]`, rc 0 always. **Relay hook-up** in
   `orchestration/lane_relay.py`: right where an accepted verdict (`ACCEPTED_RE`) is about to be reported to the coordinator, run the
   screen; if `evidenced` is False and not degraded → do NOT report ПРИНЯТО; instead send the reviewer one line in its pane
   («ВЕРДИКТ БЕЗ ЗАМЕРА: назовите команду, числа и HEAD своего прогона; сдача остаётся у вас») and log to the relay log; a returned
   («ВОЗВРАТ») verdict is never screened; degraded → pass through with a log line «сито вердикта недоступно». One JEV-VERDICT.md next to
   VERDICT.md with the noul and reason, same fingerprint-reuse idea as `jev_screen`.
3. **Fixture and tests** `orchestration/tests/test_jev_verdict_screen.py` + `orchestration/tests/fixtures/verdict_screen/`: ≥ 8 verdicts
   from real artifacts of 21.09 (`.agent/artifacts/*/VERDICT*.md` in this repo and in lane worktrees the coordinator lists in LEDGER),
   labeled: ≥ 3 evidenced acceptances (e.g. agy on task_example, grok returns with own runs are «return» → not screened), ≥ 3 stripped
   copies where you delete the measurement section (label: not evidenced). Recorded real nouls in the fixture; assert evidenced > threshold >
   stripped for every pair; flipping a label → red (mutation pair in LEDGER). Relay tests with a fake screen: evidenced → ПРИНЯТО reported;
   not evidenced → reviewer line sent, coordinator not notified; degraded → reported with the log line. Fail-closed unit: no key → degraded.
4. **Docs**: one paragraph in `docs/JEV_SYSTEM_ONE.md` («Сито вердикта») and one line in `orchestration/docs/ACCEPTANCE_SCHEMA.md`
   (what an accepting verdict must contain). `manifest.yaml` sha/version for changed hooked files (authorized).

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/jev/rules.py` (append only), new `orchestration/jev/verdict_screen.py`, `orchestration/lane_relay.py` (only the acceptance-report point + one helper; name the lines in LEDGER first), new tests + fixtures, `docs/JEV_SYSTEM_ONE.md`, `orchestration/docs/ACCEPTANCE_SCHEMA.md`, `manifest.yaml` |
| **Forbidden** | everything else; other Jev adapters and their tests; `~/.config/hollywool-agents/home/*`; TruthSource; ssh/prod; opening any live Orca panel; `lane gc --apply` |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider` | ALL GREEN, count = baseline on main (measure first) + yours |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks install` | «N pre-existing, 0 new» — measure N first |
| G3 | `python3 -m pytest orchestration/tests/test_hooks_contract.py orchestration/tests/test_jev_rules.py orchestration/tests/test_lane_relay.py -q` | green |
| G4 | mutation: flip one fixture label → recorded test red; remove the relay hook-up → relay test red; restore → green | outputs recorded |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod. Paid calls: ONLY Jev through `--keyed`, capped by
> `JEV_MAX_COST_PER_RUN=0.10` per run, at most 3 real runs; report the summed cost in RESULT. Never open, split, close or send to a live
> Orca panel except the blocker command below.
> Ignore every line on your screen that starts with `orca-gc:` — it is a broadcast for the coordinator; never run `lane gc --apply`, never register yourself as owner of a lane.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` (the push command ALONE on its line) are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## Blockers go to the reviewer, at once
A decision you cannot make → write `.agent/artifacts/<task-id>/BLOCKED.md` AND run `python3 orchestration/lane.py blocker --repo <repo-root> --lane agents-jev-verdict-screen "<one line>"` from the lane worktree. Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
`mkdir -p .agent/artifacts/<task-id> && date -Is > .agent/artifacts/<task-id>/ALIVE && echo "<agent name>" >> .agent/artifacts/<task-id>/ALIVE`

## Gates ledger
Before coding, write `.agent/artifacts/<task-id>/GATES_agents-jev-verdict-screen.md`: one checkbox per Objective item and per gate row with the exact command and expected output. Run every gate WHOLE; mutation pair outputs go to `.agent/artifacts/<task-id>/LEDGER.md`. The root `GATES.md` is off limits.

## Result
`.agent/artifacts/<task-id>/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md`: `## Acceptance attempt 1`, `Outcome`, `Reproduce`, `### Brief evidence` (one row per Objective), `### Changed files`, and a line
`- Brief: <repo-root>/orchestration/briefs/BRIEF_agents-jev-verdict-screen.md`
(exactly that single absolute path). Last line: `СТОИМОСТЬ: время <hh:mm>, заходов <N>, токены <n/a or footer>, Jev $<sum>`. Then signal DONE.
