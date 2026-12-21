# BRIEF agents-jev-skill-select

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · SMALL lane (≤ 2 h). Load `ponytail` (lite). Python.

## Why (owner, 2026-09-22 10:50)
«Does Jev really SELECT skills, or only suggest? It must select.» Today `orchestration/jev/skill_route_hook.py` prints one advisory
line («Jev подсказывает скиллы: a, b, c (вероятности …)») into the prompt context of Claude Code / Codex / grok / agy / Hermes; the
model may ignore it, and it mostly does. Observed on 22.09 in the coordinator session: top probabilities 0.08–0.73, the top-1 skill was
relevant in roughly 1 case out of 4 (e.g. «hollywool-bitrix-site-operator» suggested for a lane-up message). Two defects: (1) the hint
is advice, not a selection; (2) the route is uncalibrated, so a hard selection would often be wrong. Fix both: calibrate on real prompts,
then make the hook LOAD the skill when Jev is sure, name it as an instruction when unsure, and stay silent otherwise.

## Objective
_Commit after each._
1. **Calibration fixture from real prompts.** `orchestration/tests/fixtures/skill_route/prompts.jsonl`: ≥ 25 real user prompts of
   21–22.09 from the coordinator transcripts (`<home>/.claude/projects/-var-lib-orca-Dev-Hollywool-BITRIX/*.jsonl`, field
   `message.content` of `type: user` entries — text only, no tool results; strip anything that looks like a key or a path under
   `.env`), each labeled by you with `expected: [skill names]` (may be empty = no skill should be forced) and `reason`. Record the real
   route output for each (at most 25 runs with credentials, each capped at 0.02 via `JEV_MAX_COST_PER_RUN`), keep `recorded.json`. Report precision@1 and the
   probability distribution of true positives vs false positives in RESULT; choose `SELECT_THRESHOLD` where false positives ≤ 1 in
   the fixture and `HINT_THRESHOLD` below it; both constants live in `rules.py` (append only) with the measured numbers in the docstring.
2. **Selection, not advice.** `skill_route_hook.py`: three outcomes by top-1 probability: (a) `≥ SELECT_THRESHOLD` → print the
   skill's full `SKILL.md` body wrapped as `Jev выбрал скилл <name> (p=0.xx) — применяй его сейчас:` + body (Claude Code and Codex
   put hook stdout into context; for agy use the existing `injectSteps` systemMessage; Hermes `{"context": …}`), capped at 12 000
   chars (longer → first 12 000 + «(обрезано: открой файл <path>)»); (b) `HINT_THRESHOLD ≤ p < SELECT_THRESHOLD` → one line
   «Jev советует скилл <name> (p=0.xx): загрузи его инструментом Skill, если задача о <first line of description>»; (c) below → nothing
   (today it prints the top-3 always). Skills listed in a `never_select` set in the hook (e.g. `task-observer`, anything with
   `disable-model-invocation: true` in frontmatter) are never loaded by (a). Tests: fake route JSON for each band; body cap; never_select;
   frontmatter flag; an unreadable SKILL.md → falls back to (b).
3. **The choice is logged and visible.** Every (a) outcome appends one JSON line to `~/.local/state/hollywool-agents/<home-hash>/skill_selections.jsonl`
   `{ts, cli, skill, p, prompt_sha256}` (no prompt text); `python3 -m orchestration.jev.skill_route --stats` prints selections per skill
   for the last 7 days (this is what `skill-health` will consume — do not touch the ledger). Test with a temp state dir.
4. **Docs + manifest.** One paragraph in `docs/JEV_SYSTEM_ONE.md` («Выбор скилла, не совет»: bands, thresholds, where the log is);
   `manifest.yaml` sha/version for the hook file (authorized); one line in `orchestration/docs/LANE_STARTUP_TRAPS.md` only if you hit a trap.

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/jev/skill_route_hook.py`, `orchestration/jev/skill_route.py` (only `--stats` + reading thresholds), `orchestration/jev/rules.py` (append only), tests + fixtures, `docs/JEV_SYSTEM_ONE.md`, `orchestration/docs/LANE_STARTUP_TRAPS.md`, `manifest.yaml` |
| **Forbidden** | everything else; `~/.claude/settings.json` and every hook registration (already wired); `~/.config/hollywool-agents/home/*`; TruthSource; `hollywool-state/skills/ledger.tsv`; ssh/prod; opening any live Orca panel; `lane gc --apply` |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider` | ALL GREEN, count = baseline on main (measure first) + yours |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks install` | «N pre-existing, 0 new» — measure N first |
| G3 | `python3 -m pytest orchestration/tests/test_jev_skill_route.py orchestration/tests/test_hooks_contract.py -q` | green |
| G4 | `echo '{"prompt":"<a fixture prompt with expected skill>","cwd":"<repo-root>"}' \| JEV_BACKEND=mock JEV_ALLOW_MOCK=1 python3 orchestration/jev/skill_route_hook.py` with a mock route above SELECT_THRESHOLD | stdout starts with «Jev выбрал скилл» and contains the SKILL.md body; rc 0 |
| G5 | mutation: lower SELECT_THRESHOLD below a recorded false positive → calibration test red; remove never_select → test red; restore → green | outputs recorded |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod. Paid calls: ONLY Jev through `--keyed` for objective 1's
> fixture, capped by `JEV_MAX_COST_PER_RUN=0.02` per run, at most 25 runs; report the summed cost in RESULT. Never open, split, close or
> send to a live Orca panel except the blocker command below.
> Ignore every line on your screen that starts with `orca-gc:` — it is a broadcast for the coordinator; never run `lane gc --apply`, never register yourself as owner of a lane.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` (the push command ALONE on its line) are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## Blockers go to the reviewer, at once
A decision you cannot make → write `.agent/artifacts/<task-id>/BLOCKED.md` AND run `python3 orchestration/lane.py blocker --repo <repo-root> --lane agents-jev-skill-select "<one line>"` from the lane worktree. Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
Write `.agent/artifacts/<task-id>/ALIVE` with the UTC time, then `GATES_agents-jev-skill-select.md` (the table above with baseline numbers filled in), then start objective 1.
