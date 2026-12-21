# BRIEF agents-tests-no-paid-sieve

Repo: `<repo-root>` · Lane artifacts: `.agent/artifacts/<task-id>/` (task id — in your НАРЯД.md). · SMALL lane (≤ 1 h). Load `ponytail` (lite). Python.

## Why (coordinator, 2026-09-22 11:55 — blocks two accepted lanes)
`origin/main` prev-rev is RED: 11 tests fail (`orchestration/tests/test_lane_relay.py` ×10, `test_lanes_b_reviewer_chain.py` ×1), all with
the relay line «ПРИНЯТО без замера — сдача остаётся у проверяющего». Root cause, verified by the coordinator: `lane_relay.jev_verdict_screen`
runs `python3 -m orchestration.jev.verdict_screen … --keyed` as a subprocess with `cwd=AGENTS_HOME` (the timers' checkout
`~/.config/hollywool-agents/home`). While that checkout lacked `verdict_screen.py`, the subprocess failed → `degraded` → the old relay tests
passed; once the checkout was updated to main, every fake «ПРИНЯТО» in those tests became a REAL PAID Jev call that (correctly) found no
measurement. Two defects: (1) unit tests reach a paid backend through a subprocess; (2) the tests' green depended on the state of a
directory outside the repo. The same pattern exists for the diff sieve (`jev_screen`, same cwd) — check whether it is only saved by empty
diffs in tests.

## Objective
_Commit after each._
1. **No test reaches a paid backend.** Make both sieve subprocesses (`jev_screen`, `jev_verdict_screen`) honour a test-only switch that
   exists already — the conftest sets `JEV_ALLOW_MOCK=1`; the subprocess inherits the environment, so `JEV_BACKEND=mock` set in the same
   autouse fixture (`orchestration/tests/conftest.py`) must make both sieves use the mock backend. Verify what the mock backend answers for
   `VERDICT_EVIDENCE` and `DIFF` questions; if the mock's answer flips the old relay tests, give the mock a deterministic answer for these
   two question kinds that matches the fixtures' intent (`client.py` mock branch, append only) — do NOT change any assertion in the
   11 tests. The tests of the sieves themselves (`test_jev_verdict_screen.py`, `test_jev_diff_screen.py`) keep their own explicit patches.
2. **A guard that proves it.** A test that runs the whole `orchestration/tests` collection is too slow; instead add one test that spawns
   `jev_verdict_screen` on a temp verdict with `JEV_BACKEND=real` and `OPENROUTER_API_KEY` deleted and a fake `keyed.reexec_with_key`
   that records it was called — the relay code must NOT reach it under the test environment (i.e. the conftest switch is in force);
   and one test that asserts `client._spent == 0.0` after the full relay acceptance cycle test (reuse the existing accepted-verdict test
   as a fixture, not a copy).
3. **The subprocess runs the repo under test, not the timers' checkout.** `AGENTS_HOME` for the sieve subprocesses under pytest must
   resolve to the repository being tested (the conftest can set `AGENTS_HOME`/`HOLLYWOOL_AGENTS_HOME` or whatever `lane_relay` reads —
   find the single reader; if the module computes it from `__file__`, prefer that over the env for the subprocess `cwd`). Test: the
   subprocess `cwd` equals the repo root of the test (capture `subprocess.run` kwargs with a fake).
4. **Docs.** Three lines in `docs/JEV_SYSTEM_ONE.md` («Тесты и платные вызовы»: the switch, the guard, the cwd rule) and one line in
   `orchestration/docs/LANE_STARTUP_TRAPS.md` (green-because-home-was-stale trap). `manifest.yaml` sha/version for changed hooked files.

## Boundaries
| | |
|---|---|
| **Your files** | `orchestration/tests/conftest.py`, `orchestration/jev/client.py` (mock branch, append only), `orchestration/lane_relay.py` (only the two sieve subprocess call sites), new tests, `docs/JEV_SYSTEM_ONE.md`, `orchestration/docs/LANE_STARTUP_TRAPS.md`, `manifest.yaml` |
| **Forbidden** | everything else; every existing assertion; `~/.config/hollywool-agents/home/*`; TruthSource; ssh/prod; opening any live Orca panel; `lane gc --apply`; any `--keyed` or real Jev call |

## Gates (run whole, paste actual output into LEDGER.md)
| # | Command | Expected |
|---|---|---|
| G1 | `python3 -m pytest orchestration/tests install/tests -q -p no:cacheprovider` | ALL GREEN (baseline on main: 11 failed, 1475 passed — you must reach 0 failed + yours) |
| G2 | `<home>/Dev/Hollywool-BITRIX/.venv/bin/ruff check orchestration hooks install` | «N pre-existing, 0 new» — measure N first |
| G3 | `env -u OPENROUTER_API_KEY python3 -m pytest orchestration/tests/test_lane_relay.py orchestration/tests/test_lanes_b_reviewer_chain.py -q -p no:cacheprovider` | green, and `hw-secrets` never invoked (wrap it: put a fake `hw-secrets` first on PATH that writes a marker file and exits 1; marker absent after the run) |
| G4 | mutation: remove the `JEV_BACKEND` line from the conftest → the guard test of objective 2 goes red; restore → green | outputs recorded |

## Navigation ladder (use in this order; no bare grep over the tree)
`ripwire . --for="<english question>"` → Serena `find_symbol` → `CODE_INDEX_FALLBACK=literal rg -F <text> <explicit path>` last.

## Discipline (verbatim, non-negotiable)
> Preserve the original code and the logic of the original code as much as possible.
> Do not delete, skip, weaken, or narrow tests to make the goal pass. A failing test you did not
> write is a message to the coordinator, not something to edit.
> No renames, no import reformatting, no fixing of neighbours. Minimum code, reuse what exists,
> no abstractions for the future.
> Do not read `.env`, do not print key or token values. No ssh, no prod. No paid calls at all. Never open, split, close or
> send to a live Orca panel except the blocker command below.
> Ignore every line on your screen that starts with `orca-gc:` — it is a broadcast for the coordinator; never run `lane gc --apply`, never register yourself as owner of a lane.
> Could not verify something → write exactly that. A guess is not accepted.
> Commit on the lane branch after each objective and `git push -u origin <branch>` (the push command ALONE on its line) are REQUIRED for delivery. Do NOT open a PR and do NOT merge.
> Do not commit `.agent/` (it is gitignored); artifacts stay in the worktree.

## Blockers go to the reviewer, at once
A decision you cannot make → write `.agent/artifacts/<task-id>/BLOCKED.md` AND run `python3 orchestration/lane.py blocker --repo <repo-root> --lane agents-tests-no-paid-sieve "<one line>"` from the lane worktree. Then continue with the next objective that does not depend on it. Never stop silently with a status note.

## First action: ALIVE
Write `.agent/artifacts/<task-id>/ALIVE` with the UTC time, then `GATES_agents-tests-no-paid-sieve.md` (the table above with baseline numbers filled in), then start objective 1.
