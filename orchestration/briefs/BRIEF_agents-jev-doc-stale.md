# BRIEF agents-jev-doc-stale

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · MEDIUM lane (≤ 2 h). Load `ponytail` (lite). Python.

## Why (owner, 2026-09-21 22:40)
«Надо актуализировать документацию — используй Jev, чтобы определить, что и где править». Today `main` moved a lot
(`git log origin/main --since=2026-09-20T09:00 --oneline` — ~120 commits: visible 2×2 lane tabs, reviewer chain, `lane close`
fingerprint, `<task-id>` artifacts, LAUNCH → `roster.yaml`, `jev.dispatch.available`, `default_worker`/`default_reviewer`,
shepherd chain, temporary records, gc semantics). The docs were not moved with it. Jev (TypeSafe decisions API, `orchestration/jev/`)
answers noul questions on a state; it names the stale passages, a human or a lane edits them. There is no doc question kind in
`orchestration/jev/rules.py` yet (AXES, GUARD, SELF_CHECK, NIGHT, SKILL_ROUTE, CATALOG only). Pattern to copy: `orchestration/jev/night.py`
(one state → one noul, ≤ 4 parallel, fail-closed on `JevUnavailable`, `--keyed` re-exec via `orchestration/jev/keyed.py`).

## Objective
_Commit after each._
1. **Question kind `DOC_STALE` in `rules.py`** (append, nothing above changes): `DOC_STALE` dict (instructions / true_when / false_when in
   English), `DOC_STALE_THRESHOLD = 0.7`, `doc_stale_question()` like `night_question()`. State = one JSON object
   `{path, heading, section, doc_last_commit, commits_since:[subjects]}`. true_when: the section asserts a command, default, path, file
   layout, model, rule or number that the listed commits changed, or omits a rule those commits introduced. false_when: the section is
   consistent with the commits or independent of them. Note the docstring rule of `rules.py`: a question change needs a measured fixture
   (objective 3) — this brief authorizes the append.
2. **Adapter `orchestration/jev/doc_stale.py` + CLI** `python3 -m orchestration.jev.doc_stale --roots <dir|file>... [--since <git date>]
   [--min-chars 200] [--json] [--backend real|mock] [--keyed]`. Split each `*.md` under the roots into sections by heading (`#`…`###`;
   text before the first heading is its own section); skip sections shorter than `--min-chars`; `doc_last_commit` = `git log -1 --format=%ci
   -- <file>`; `commits_since` = subjects of commits after that date in the file's repo, capped at 60 (`--since` overrides the start).
   Deterministic pre-filter BEFORE Jev: a file whose last commit is newer than every other commit in the repo has no `commits_since` → skipped,
   counted as `not_candidate`. One Jev request per section, ≤ 4 parallel, `JEV_MAX_COST_PER_RUN` respected (set it to `0.30` for your
   runs, say so in LEDGER); `JevUnavailable` → zero verdicts, `degraded=true`, rc 0. Output sorted by noul desc: `noul  path:line  heading
   — first contradicting commit subject`, footer `doc_stale: N stale of M sections (K not_candidate), $cost, degraded=…`. `--json` = the list.
   Mask values through `client` as every other adapter does (no key, no `.env` text in state).
3. **Fixture and tests** `orchestration/tests/test_jev_doc_stale.py` + `orchestration/tests/fixtures/doc_stale/` with ≥ 8 labeled sections
   (≥ 3 stale, ≥ 3 current) taken from today's facts, e.g. stale: a text saying terra is the default worker (`prev-rev` made it glm-flash);
   a text saying `lane up` needs `--worker`/`--reviewer` (`prev-rev`: both default to `auto`); a text with artifacts under
   `.agent/artifacts/<lane>/` (`prev-rev`: `<task-id>`); a text saying relay opens a new grok panel per RESULT (`4668941`: sends to
   `reviewer_handle`). Current: the `default_reviewer` paragraph of `BRIEF_agents-roster-default-reviewer.md`; the «Граница ключа» section
   of `docs/JEV_SYSTEM_ONE.md`. Tests with `--backend mock` where the mock backend is deterministic, PLUS one recorded-answers test: store the
   real noul values you measured in the fixture JSON and assert stale > threshold > current for every labeled pair; flipping one label
   → red (record the mutation pair in LEDGER). Fail-closed test: no key → `degraded` and zero stale. Section splitter unit tests (heading
   levels, preamble, `--min-chars`).
4. **Run it for real and publish the list.** `--keyed` (key via `hw-secrets`, `JEV_MAX_COST_PER_RUN=0.30`) over:
   agents repo roots `README.md CANON.md docs orchestration/docs install/*.md`; core repo roots
   `<home>/Dev/Hollywool-BITRIX/{CLAUDE.md,AGENTS.md,docs/kb,docs/adr,docs/plans/2026-09-20-logictim-cutover-plan.md}` (core is
   READ-ONLY for you; its `git log` runs with `git -C`). Write `orchestration/docs/DOC_STALE_2026-09-21.md`: schema first (ASCII box: sections
   scanned / stale / cost per repo), then one table per repo — `path:line`, noul, heading, the contradicting commit, a one-line proposed
   correction. Texts under symlinks to TruthSource (`~/.agents/skills/orchestration`, `policies/`) are NOT scanned and NOT edited (branch + PR
   only; see `orchestration/docs/TRUTHSOURCE_PR40_corrections.md`).
5. **Apply the agents-repo part of the list** (only rows with noul ≥ threshold, only files in this repo, only the sentence that is wrong):
   minimal factual edits, one commit `docs: актуализация по DOC_STALE_2026-09-21 (N правок)`; every edit cites the commit that made the old text
   stale in the LEDGER. Core-repo rows stay in the report for the coordinator (another lane). `manifest.yaml` sha/version for changed
   hooked files (authorized).

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/jev/rules.py` (append only), new `orchestration/jev/doc_stale.py`, new tests + fixtures above, `orchestration/docs/DOC_STALE_2026-09-21.md`, `manifest.yaml`; in objective 5 the `.md` files of THIS repo named by the report |
| **Forbidden** | everything else; other Jev adapters and their tests; `~/.config/hollywool-agents/home/*`; `<home>/Dev/Hollywool-BITRIX` (read-only via `git -C`); TruthSource and every symlinked skill/policy text; briefs; ssh/prod; opening any live Orca panel; `lane gc --apply` |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests -q -p no:cacheprovider` | ALL GREEN, count = baseline on main `prev-rev` (measure first) + yours |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks install` | «N pre-existing, 0 new» — measure N first |
| G3 | `python3 -m pytest orchestration/tests/test_hooks_contract.py orchestration/tests/test_jev_rules.py -q` | green |
| G4 | mutation: flip one fixture label → recorded-answers test red; restore → green | outputs recorded |
| G5 | `python3 -m orchestration.jev.doc_stale --roots orchestration/docs --backend mock` | rc 0, footer line present |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod. Paid calls: ONLY Jev through `--keyed`, capped by
> `JEV_MAX_COST_PER_RUN=0.30` per run, at most 3 real runs; report the summed cost in RESULT. Never open, split, close or send to a live
> Orca panel except the blocker command below.
> Ignore every line on your screen that starts with `orca-gc:` — it is a broadcast for the coordinator; never run `lane gc --apply`, never register yourself as owner of a lane.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` (the push command ALONE on its line) are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## Blockers go to the reviewer, at once
A decision you cannot make → write `.agent/artifacts/<task-id>/BLOCKED.md` AND run `python3 orchestration/lane.py blocker --repo <repo-root> --lane agents-jev-doc-stale "<one line>"` from the lane worktree. Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
`mkdir -p .agent/artifacts/<task-id> && date -Is > .agent/artifacts/<task-id>/ALIVE && echo "<agent name>" >> .agent/artifacts/<task-id>/ALIVE`

## Gates ledger
Before coding, write `.agent/artifacts/<task-id>/GATES_agents-jev-doc-stale.md`: one checkbox per Objective item and per gate row with the exact command and expected output. Run every gate WHOLE; mutation pair outputs go to `.agent/artifacts/<task-id>/LEDGER.md`. The root `GATES.md` is off limits.

## Result
`.agent/artifacts/<task-id>/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md`: `## Acceptance attempt 1`, `Outcome`, `Reproduce`, `### Brief evidence` (one row per Objective), `### Changed files`, and a line
`- Brief: <repo-root>/orchestration/briefs/BRIEF_agents-jev-doc-stale.md`
(exactly that single absolute path). Last line: `СТОИМОСТЬ: время <hh:mm>, заходов <N>, токены <n/a or footer>, Jev $<sum>`. Then signal DONE.
