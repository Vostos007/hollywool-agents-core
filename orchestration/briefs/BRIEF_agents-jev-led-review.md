# BRIEF agents-jev-led-review

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · SMALL lane (≤ 2 h). Load `ponytail` (lite). Python.

## Why (owner, 2026-09-22 10:40)
«Jev must be used ACTIVELY during review, to make reviews faster and to avoid wasting model tokens.» Today the relay already runs
Jev's diff sieve on every delivery (`lane_relay.jev_screen` → `JEV.md` next to RESULT + the «СДАЧА … jev: N чисто / M подозр.» line),
but the reviewer's brief (`lane_start.reviewer_brief`, ПРОВЕРКА.md) never mentions JEV.md: the reviewer reads the whole diff, reruns
everything, and spends 25 minutes (agy) on a diff Jev called clean. Fix the loop end to end: Jev's sieve DIRECTS the review, the reviewer
reads only what Jev flagged plus the gates, and the depth of the review is a Jev decision, not a habit.

## Objective
_Commit after each._
1. **Review plan from the sieve.** New `orchestration/jev/review_plan.py`: `plan(jev_md: Path, result_md: Path, diff_stat) -> ReviewPlan`
   with `mode: light|focused|full`, `hunks: [(file, lines, axis, score)]` (the suspicious hunks from JEV.md, sorted by score),
   `must_run: [commands]` (the brief's gate commands, parsed from RESULT.md «Reproduce» / GATES), `skip: [files]` (clean files),
   `budget_minutes`, `reason`. Rules, deterministic (no paid call): `light` = 0 suspicious hunks AND diff ≤ 150 lines AND no
   money/secrets/prod path touched (list the path patterns in one constant, reuse `diff_screen` axes names); `focused` = suspicious
   hunks exist but all < 0.85 and the diff ≤ 600 lines; `full` = anything else, or `degraded=True` (sieve unavailable → the reviewer reads
   everything: fail-closed). Unit tests with three real JEV.md fixtures from this repo's lanes of 21–22.09 (copy them into
   `orchestration/tests/fixtures/review_plan/`), one per mode; mutation: change one score above 0.85 → mode flips (record in LEDGER).
2. **The reviewer's brief follows the plan.** `lane_relay`: at the «СДАЧА attempt N …» delivery point (line ≈1323) write
   `.agent/artifacts/<task>/REVIEW_PLAN.md` from `review_plan.plan(...)` and put the mode + hunk count into the delivery line
   («… jev: 21 чисто / 3 подозр. · план проверки: focused, 3 ханка, ≤ 12 мин, REVIEW_PLAN.md»). `lane_start.reviewer_brief`
   (both the pi and the default text): add a «## Порядок проверки» section: (a) open JEV.md and REVIEW_PLAN.md first; (b) `light`:
   run `must_run` gates yourself, spot-check ONE random file from the diff, do not reread the rest; (c) `focused`: read only the
   listed hunks + the tests that cover them, run gates; (d) `full`: as today; (e) whatever the mode, the verdict must cite the plan mode
   and every suspicious hunk with «подтверждено/ложная тревога» — the coordinator's verdict screen (`verdict_screen`, lane
   agents-jev-verdict-screen, may land on main while you work: merge origin/main before delivery) rejects an acceptance without that.
   Tests: brief text contains the section for both variants; relay test with a fake sieve → REVIEW_PLAN.md written and the delivery line
   carries the mode; degraded sieve → mode full and the line says «сито недоступно — полная проверка».
3. **Jev decides the depth when the rule is unsure.** Only when the deterministic rule lands in `focused` with ≥ 1 hunk in 0.70–0.85:
   ask Jev one question `REVIEW_DEPTH` (append to `rules.py`: instructions EN, true_when «the flagged hunks need a full read of the
   surrounding module», threshold 0.7) with the state = JEV.md table + RESULT «Outcome evidence» lines; true → mode full. Fail-closed:
   no key → stay focused (the rule's answer), log «глубину решило правило». Fixture with recorded nouls (≥ 4, two per side), same
   docstring rule as every question; cost cap `JEV_MAX_COST_PER_RUN=0.05`, at most 3 real runs for the fixture.
4. **Docs + measurement.** One section «Проверка, ведомая Jev» in `docs/JEV_SYSTEM_ONE.md` (modes, who writes REVIEW_PLAN.md, what the
   verdict must cite); one line in `orchestration/docs/ACCEPTANCE_SCHEMA.md`. `lane stats` gains `review_minutes` per lane when
   ПРОВЕРКА.ПРИНЯЛ and VERDICT.md mtimes exist (so the owner can see the speed-up); `manifest.yaml` sha/version for hooked files (authorized).

## Boundaries
| | |
|---|---|
| **Your files** | new `orchestration/jev/review_plan.py`, `orchestration/jev/rules.py` (append only), `orchestration/lane_relay.py` (delivery point only — name the lines in LEDGER first), `orchestration/lane_start.py` (`reviewer_brief` only), `orchestration/lane_stats.py`, tests + fixtures, `docs/JEV_SYSTEM_ONE.md`, `orchestration/docs/ACCEPTANCE_SCHEMA.md`, `manifest.yaml` |
| **Forbidden** | everything else; `verdict_screen.py` (another lane owns it); `~/.config/hollywool-agents/home/*`; TruthSource; ssh/prod; opening any live Orca panel; `lane gc --apply` |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider` | ALL GREEN, count = baseline on main (measure first) + yours |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks install` | «N pre-existing, 0 new» — measure N first |
| G3 | `python3 -m orchestration.jev.review_plan <fixture JEV.md> <fixture RESULT.md> --json` for the three fixtures | modes light / focused / full, rc 0 |
| G4 | mutation: score 0.80 → 0.90 in the focused fixture → mode test red; remove the brief section → brief test red; restore → green | outputs recorded |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod. Paid calls: ONLY Jev through `--keyed` for objective 3's
> fixture, capped by `JEV_MAX_COST_PER_RUN=0.05`, at most 3 real runs; report the summed cost in RESULT. Never open, split, close or
> send to a live Orca panel except the blocker command below.
> Ignore every line on your screen that starts with `orca-gc:` — it is a broadcast for the coordinator; never run `lane gc --apply`, never register yourself as owner of a lane.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` (the push command ALONE on its line) are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## Blockers go to the reviewer, at once
A decision you cannot make → write `.agent/artifacts/<task-id>/BLOCKED.md` AND run `python3 orchestration/lane.py blocker --repo <repo-root> --lane agents-jev-led-review "<one line>"` from the lane worktree. Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
Write `.agent/artifacts/<task-id>/ALIVE` with the UTC time, then `GATES_agents-jev-led-review.md` (the table above with baseline numbers filled in), then start objective 1.
