# BRIEF agents-lane-venv-and-jev

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/agents-lane-venv-and-jev/` · TINY lane (≤ 45 min). Load `ponytail` (lite). Python only.

## Why (coordinator, 2026-09-20)
Two tool gaps observed on 20.09 while running lanes for Hollywool-BITRIX, both open:
1. A lane worktree created by `orchestration/lane_start.py` (`git worktree add -b <branch> <dir> origin/main`, ~line 1015) has no `.venv`, so agents fall back to
   system python and the project's unit tests (`.venv/bin/python -m pytest tests/unit`) cannot run — several lane results were unverifiable.
2. The Jev shell guard (`orchestration/jev/guard.py`, `risky()` / `RISK_RE`) sends `git commit -m … && git push -u origin feat/<lane>` to the model because of the
   `\bgit\s+push\b` marker; the model answered noul 0.91 «трогает прод» and blocked the pi agent's delivery push on a lane branch. Delivery on a lane branch is
   the REQUIRED last step of every brief, so this block defeats the pipeline; the coordinator had to commit by hand.

## Objective
1. `lane_start.py`: right after a successful `git worktree add`, if `<repo>/.venv` exists and `<lane_dir>/.venv` does not, create a symlink
   `<lane_dir>/.venv -> <repo>/.venv` (absolute target). Log one line. Never copy, never install. A repo without `.venv` → nothing happens.
2. `jev/guard.py`: a deterministic pre-filter `safe_lane_push(command) -> bool` that recognises a delivery push and only that: the ONLY `git push` occurrences in the
   command match `git push (-u |--set-upstream )?origin <branch>` where `<branch>` matches `^(feat|fix|chore|docs|codex)/[A-Za-z0-9._-]+$` and the command contains no
   `--force`, `-f`, `+refs`, `--delete`, `main`, `master`, `release`. When true, the `git push` marker is removed from the risk decision (i.e. `risky()` treats the
   command as if that push were not there; other markers such as `sudo`, `ssh`, `scripts/` still count). Module docstring gets two lines on why (link this brief).
3. Tests in `orchestration/tests/`: (a) `test_lane_start_venv_symlink`: worktree of a tmp repo with `.venv` dir → symlink created pointing at the repo `.venv`;
   repo without `.venv` → no symlink — catches «venv missing in lane» and «copy instead of link»; (b) `test_guard_safe_lane_push`: `git commit -m x && git push -u origin
   feat/core-schema` → `risky()` False; `git push origin main` → True; `git push --force origin feat/x` → True; `git push -u origin feat/x && sudo systemctl restart y` →
   True — each case states the bug it catches (the third catches «force push whitelisted», the fourth «push whitelist hides other risk»).

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/lane_start.py` (one block after worktree add), `orchestration/jev/guard.py` (`safe_lane_push` + `risky`), two test files |
| **Forbidden** | `jev/rules.py`, `jev/client.py`, `GUARD_THRESHOLD`, `LAUNCH` table, `delivery_proof`, `.agent/artifacts/jev-astra-fixes/**` (another lane's ledger, leave its dirty state alone), ssh/prod |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests -q -p no:cacheprovider` | ALL GREEN, count = 160 + yours (state both) |
| G2 | `ruff check orchestration` | clean (or state the pre-existing findings unchanged by you) |
| G3 | mutation pair: make `safe_lane_push` return True for `main` → test (b) case 2 red; restore → green | both outputs recorded |
| G4 | `python3 orchestration/lane_start.py --help` | prints usage (import intact) |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod, no paid calls.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch and `git push -u origin <branch>` are REQUIRED for delivery (the relay
> refuses unpushed work). Do NOT open a PR and do NOT merge — acceptance and merge belong to the coordinator.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## First action: ALIVE
`mkdir -p .agent/artifacts/agents-lane-venv-and-jev && date -Is > .agent/artifacts/agents-lane-venv-and-jev/ALIVE && echo "<agent name>" >> .agent/artifacts/agents-lane-venv-and-jev/ALIVE`

## Gates ledger
Before coding, write `.agent/artifacts/agents-lane-venv-and-jev/GATES_agents-lane-venv-and-jev.md`: one checkbox per Objective item and per gate row, each with the exact
command and its expected output. Run every gate WHOLE. For every new rule add a mutation pair (break it → red, restore → green) and
record both outputs in `.agent/artifacts/agents-lane-venv-and-jev/LEDGER.md`. The root `GATES.md` is off limits.

## Result
`.agent/artifacts/agents-lane-venv-and-jev/RESULT.md` per `orchestration/docs/ACCEPTANCE_SCHEMA.md`: `## Acceptance attempt 1`,
`Outcome`, `Reproduce`, a `### Brief evidence` table with one row per Objective number, `### Changed files`, and a line
`- Brief: <repo-root>/orchestration/briefs/BRIEF_agents-lane-venv-and-jev.md`
(exactly that single absolute path, nothing else on the line). Last line: `СТОИМОСТЬ: время <hh:mm>, заходов <N>, токены <n/a or footer>`.
Then signal DONE to the coordinator (`python3 scripts/lane_send.py` is wired by the lane; if absent, write `DONE` as the last line of RESULT.md).
