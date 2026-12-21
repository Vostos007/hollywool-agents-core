# BRIEF agents-model-dossier

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · SMALL lane (≤ 2 h). Load `ponytail` (lite). Python + YAML.

## Why (owner, 2026-09-21 23:50)
«Nothing is default. There are only priorities — e.g. glm-5.3-flash is worker №1 — and everything is decided dynamically from the
models and their abilities. For that Jev needs a dossier file.» Today the roster carries `default_worker` / `default_reviewer` flags and
`dispatch._preference_key` ranks by them; Jev's `dispatch.admit` sees no evidence about what a model is good at. This lane replaces the
flags with per-role priorities and gives Jev a structured, dated, sourced dossier. Raw evidence, already collected by the coordinator:
`orchestration/docs/MODEL_DOSSIER_SEED_2026-09-22.md` — READ IT FIRST, especially «Owner's words» (22.09); the dossier must not invent facts beyond it.
Two owner facts become DATA fields, not prose: per-model `provider` (codex/anthropic/opencode/antigravity/grok/pi) and, for opencode
models, `peak_window: {tz: Europe/Paris, from: "08:00", to: "12:00", cost_factor: 3}`; `reasoning: {min, max, typical}` per model. The loader
exposes `peak_now(model, now)` and the dispatch block shows «peak ×3» for such a model inside the window (tested with a fixed clock).
In-session model switching on limits is NOT this lane (the shepherd owns it); the dossier only carries `limit_window_hours: 5` per provider.

## Objective
_Commit after each._
1. **Priorities instead of defaults.** `roster.yaml`: remove `default_worker` / `default_reviewer`; add `priority: {worker: N, reviewer: N}`
   (1 = first among equals; absent role = no priority, sorted after all prioritized ones, then by cost as today). Values from the seed:
   glm-flash worker 1, glm-5.3 worker 2 / reviewer 3, luna worker 3, zen-* worker 4, agy reviewer 1 / worker 5, grok reviewer 2
   (subscription may lapse — owner 22.09; `available` already filters a missing CLI), sonnet reviewer 4, terra/pi/codex-spark no priority (reserve). `dispatch._preference_key` → (priority or 99, cost rank);
   `lane.roster_default_worker` → `roster_priority(home, role)` returning the id with the smallest priority among AVAILABLE models
   (`dispatch.available`); `lane_start.default_reviewer_id` uses the same helper. Find every reader of `default_worker|default_reviewer`
   (tests, docs, `LANE_BRIEF_TEMPLATE.md`, `docs/JEV_SYSTEM_ONE.md`) and update it — the old keys must become a validation
   ERROR in roster loading («default_* is forbidden: use priority»), with a test.
2. **Dossier file + loader.** `orchestration/models/dossier.yaml`: one entry per roster id: `strengths: [..]`, `weaknesses: [..]`,
   `fit: [..]`, `not_for: [..]`, `evidence: [{date, source: own|near|web, text, url|lane}]`, `updated`. Content = the seed, condensed
   (≤ 6 lines per model, every line traceable to a seed row). Loader `orchestration/jev/dossier.py`: `load(home) -> dict[id, Entry]`,
   validates ids against roster (unknown id → error), marks evidence older than 60 days `stale: true`; CLI
   `python3 -m orchestration.jev.dossier [--json] [--stale]` rc 0.
3. **Jev sees the dossier.** In `dispatch.admit` state (the text Jev reads to pick worker/reviewer) append a compact block per candidate:
   `id · priority · fit · not_for · last evidence date` (≤ 120 chars per model; cap the block at 2 000 chars, drop `evidence` text, keep
   dates). Add to `rules.py` (append only) the sentence in the dispatch question's instructions that priority is a weight and the
   dossier's `not_for` is a hard exclusion for that task type. Fixture test with the real question payload: state contains the block;
   a model whose `not_for` matches the brief's declared task type is excluded before Jev is asked (deterministic, no paid call).
4. **Refresh.** `python3 orchestration/lane.py stats --dossier` (or a new `dossier refresh` subcommand — pick the smaller diff) appends
   `[own]` evidence rows from lane stats (lanes delivered/returned, mean minutes) with today's date, idempotent per (model, date).
   Docs: one section «Досье моделей и приоритеты» in `docs/JEV_SYSTEM_ONE.md` (what the file is, who updates it, the 60-day rule,
   the weekly Tavily step done by the coordinator — not by this code). `manifest.yaml` sha/version for changed hooked files (authorized).

## Boundaries
| | |
|---|---|
| **Your files** | `roster.yaml`, `orchestration/jev/dispatch.py`, `orchestration/jev/rules.py` (append only), new `orchestration/jev/dossier.py`, new `orchestration/models/dossier.yaml`, `orchestration/lane.py` (roster helper + stats flag), `orchestration/lane_start.py` (only `default_reviewer_id`), `orchestration/lane_stats.py`, tests + fixtures, `docs/JEV_SYSTEM_ONE.md`, `orchestration/docs/LANE_BRIEF_TEMPLATE.md`, `manifest.yaml` |
| **Forbidden** | everything else; `~/.config/hollywool-agents/home/*`; TruthSource; ssh/prod; opening any live Orca panel; `lane gc --apply`; any web/Tavily call (evidence comes from the seed only) |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider` | ALL GREEN, count = baseline on main (measure first: 1432 passed, 1 skipped at prev-rev) + yours |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks install` | «N pre-existing, 0 new» — measure N first |
| G3 | `python3 -c "import yaml; yaml.safe_load(open('roster.yaml')); yaml.safe_load(open('orchestration/models/dossier.yaml'))"` and `python3 -m orchestration.jev.dossier --stale` | rc 0, no unknown ids |
| G4 | mutation: put `default_worker: true` back into roster → loader test red; set glm-flash `priority.worker: 9` → dispatch order test red; restore → green | outputs recorded |
| G5 | dispatch order test with a fake `available` (all models present): worker order starts glm-flash, glm-5.3, luna; reviewer order starts grok, agy, glm-5.3 | green, no panel opened |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod. No paid calls at all: every test is deterministic
> (no `--keyed`, no `JEV_ALLOW_MOCK` outside tests). Never open, split, close or send to a live Orca panel except the blocker command below.
> Ignore every line on your screen that starts with `orca-gc:` — it is a broadcast for the coordinator; never run `lane gc --apply`, never register yourself as owner of a lane.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` (the push command ALONE on its line) are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## Blockers go to the reviewer, at once
A decision you cannot make → write `.agent/artifacts/<task-id>/BLOCKED.md` AND run `python3 orchestration/lane.py blocker --repo <repo-root> --lane agents-model-dossier "<one line>"` from the lane worktree. Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
Write `.agent/artifacts/<task-id>/ALIVE` with the UTC time, then `GATES_agents-model-dossier.md` (the table above with baseline numbers filled in), then start objective 1.
